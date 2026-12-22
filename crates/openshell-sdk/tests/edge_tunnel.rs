// SPDX-License-Identifier: Apache-2.0

use std::time::Duration;

use futures::{SinkExt, StreamExt};
use openshell_sdk::edge_tunnel::EdgeTunnel;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio_tungstenite::{WebSocketStream, accept_hdr_async, tungstenite::Message};

#[expect(
    clippy::result_large_err,
    reason = "tungstenite fixes the callback error type"
)]
async fn accept_upgrade(listener: &TcpListener, token: &str) -> WebSocketStream<TcpStream> {
    use tokio_tungstenite::tungstenite::handshake::server::{Request, Response};

    let (socket, _) = listener.accept().await.unwrap();
    accept_hdr_async(socket, |request: &Request, response: Response| {
        assert_eq!(request.uri().path(), "/_ws_tunnel");
        assert_eq!(request.headers()["Cf-Access-Token"], token);
        assert_eq!(request.headers()["Cf-Access-Jwt-Assertion"], token);
        assert_eq!(
            request.headers()["Cookie"],
            format!("CF_Authorization={token}")
        );
        Ok(response)
    })
    .await
    .unwrap()
}

#[tokio::test]
async fn each_stream_uses_its_own_upgrade_and_closes_with_its_caller() {
    tokio::time::timeout(Duration::from_secs(5), async {
        let edge = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let gateway = format!("http://{}", edge.local_addr().unwrap());
        let first = EdgeTunnel::new(&gateway, "first").unwrap();
        let second = EdgeTunnel::new(&gateway, "second").unwrap();
        let (first, mut first_ws) = tokio::join!(first.connect(), accept_upgrade(&edge, "first"));
        let (second, mut second_ws) =
            tokio::join!(second.connect(), accept_upgrade(&edge, "second"));
        let mut first = first.unwrap();
        let mut second = second.unwrap();

        first.write_all(b"one").await.unwrap();
        assert_eq!(
            first_ws.next().await.unwrap().unwrap(),
            Message::binary(b"one".as_slice())
        );
        drop(first);
        assert!(matches!(
            first_ws.next().await.unwrap().unwrap(),
            Message::Close(_)
        ));

        second_ws
            .send(Message::binary(b"two".as_slice()))
            .await
            .unwrap();
        let mut bytes = [0; 3];
        second.read_exact(&mut bytes).await.unwrap();
        assert_eq!(&bytes, b"two");
        second_ws.close(None).await.unwrap();
        assert_eq!(second.read(&mut bytes).await.unwrap(), 0);
    })
    .await
    .expect("edge streams timed out");
}
