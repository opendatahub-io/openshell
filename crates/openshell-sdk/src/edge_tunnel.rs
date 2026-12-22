// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

//! Edge-authenticated WebSocket connections.
//!
//! Each connection carries a byte stream in WebSocket frames. The edge
//! authenticates the upgrade request before the caller receives the stream.

use crate::error::{Result, SdkError};
use futures::stream::{SplitSink, SplitStream};
use futures::{SinkExt, StreamExt};
use openshell_core::net::set_tcp_nodelay_best_effort;
use tokio::io::{AsyncReadExt, AsyncWriteExt, DuplexStream};
use tokio::net::TcpStream;
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::http::HeaderValue;
use tokio_tungstenite::{MaybeTlsStream, WebSocketStream};
use tracing::debug;

/// Dials edge-authenticated byte streams to one gateway.
pub struct EdgeTunnel {
    ws_url: String,
    token_header: HeaderValue,
    cookie_header: HeaderValue,
}

impl EdgeTunnel {
    /// Configure the WebSocket endpoint and the token used for each upgrade.
    pub fn new(gateway_endpoint: &str, edge_token: &str) -> Result<Self> {
        let ws_url = format!(
            "{}/_ws_tunnel",
            gateway_endpoint
                .replacen("https://", "wss://", 1)
                .replacen("http://", "ws://", 1)
                .trim_end_matches('/')
        );
        let mut token_header = HeaderValue::from_str(edge_token)
            .map_err(|e| SdkError::auth(format!("invalid edge token header value: {e}")))?;
        let mut cookie_header = HeaderValue::from_str(&format!("CF_Authorization={edge_token}"))
            .map_err(|e| SdkError::auth(format!("invalid edge token cookie value: {e}")))?;
        token_header.set_sensitive(true);
        cookie_header.set_sensitive(true);
        Ok(Self {
            ws_url,
            token_header,
            cookie_header,
        })
    }

    /// Open a new WebSocket and return its in-process byte stream.
    pub async fn connect(&self) -> Result<DuplexStream> {
        let ws_stream = open_ws(self).await?;
        let (client, bridge) = tokio::io::duplex(64 * 1024);
        let (reader, writer) = tokio::io::split(bridge);
        let (sink, source) = ws_stream.split();
        tokio::spawn(async move {
            tokio::select! {
                () = copy_to_ws(reader, sink) => {}
                () = copy_from_ws(source, writer) => {}
            }
        });
        Ok(client)
    }
}

async fn open_ws(config: &EdgeTunnel) -> Result<WebSocketStream<MaybeTlsStream<TcpStream>>> {
    let mut request = (&config.ws_url)
        .into_client_request()
        .map_err(|e| SdkError::invalid_config(format!("invalid tunnel URL: {e}")))?;

    // Inject the bearer token via multiple headers for compatibility with
    // Cloudflare Access (which checks `Cf-Access-Token`, the
    // `CF_Authorization` cookie, and the `Cf-Access-Jwt-Assertion` header).
    request
        .headers_mut()
        .insert("Cf-Access-Token", config.token_header.clone());
    request
        .headers_mut()
        .insert("Cf-Access-Jwt-Assertion", config.token_header.clone());
    request
        .headers_mut()
        .insert("Cookie", config.cookie_header.clone());

    debug!(url = %config.ws_url, "opening WebSocket to edge");

    let (ws_stream, response) =
        tokio_tungstenite::connect_async(request)
            .await
            .map_err(|error| {
                let message = format!("WebSocket connect failed: {error}");
                if config.ws_url.starts_with("wss://")
                    && crate::transport::is_definitive_transport_error(&error)
                {
                    SdkError::tls(message)
                } else {
                    SdkError::connect(message)
                }
            })?;

    let tcp = match ws_stream.get_ref() {
        MaybeTlsStream::Plain(tcp) => Some(tcp),
        MaybeTlsStream::Rustls(tls) => Some(tls.get_ref().0),
        // `MaybeTlsStream` is #[non_exhaustive]; surface any future/unknown
        // variant so a silent TCP_NODELAY miss doesn't go unnoticed.
        _ => {
            debug!("edge tunnel: unrecognized MaybeTlsStream variant; skipping TCP_NODELAY");
            None
        }
    };
    if let Some(tcp) = tcp {
        set_tcp_nodelay_best_effort(tcp);
    }

    debug!(
        status = %response.status(),
        "WebSocket connected to edge"
    );

    Ok(ws_stream)
}

async fn copy_to_ws(
    mut reader: tokio::io::ReadHalf<DuplexStream>,
    mut ws_sink: SplitSink<WebSocketStream<MaybeTlsStream<TcpStream>>, Message>,
) {
    let mut buf = vec![0u8; 32 * 1024];
    loop {
        match reader.read(&mut buf).await {
            Ok(0) => {
                // EOF — send a close frame.
                let _ = ws_sink.close().await;
                break;
            }
            Ok(n) => {
                if ws_sink
                    .send(Message::Binary(buf[..n].to_vec().into()))
                    .await
                    .is_err()
                {
                    break;
                }
            }
            Err(e) => {
                debug!(error = %e, "tunnel stream read error");
                let _ = ws_sink.close().await;
                break;
            }
        }
    }
}

async fn copy_from_ws(
    mut ws_source: SplitStream<WebSocketStream<MaybeTlsStream<TcpStream>>>,
    mut writer: tokio::io::WriteHalf<DuplexStream>,
) {
    while let Some(msg) = ws_source.next().await {
        match msg {
            Ok(Message::Binary(data)) => {
                if writer.write_all(&data).await.is_err() {
                    break;
                }
            }
            Ok(Message::Close(_)) => break,
            Ok(Message::Ping(_) | Message::Pong(_) | Message::Frame(_)) => {
                // Handled automatically by tungstenite.
            }
            Ok(Message::Text(text)) => {
                // Some proxies send text frames — treat as binary.
                if writer.write_all(text.as_bytes()).await.is_err() {
                    break;
                }
            }
            Err(e) => {
                debug!(error = %e, "ws read error");
                break;
            }
        }
    }
    let _ = writer.shutdown().await;
}
