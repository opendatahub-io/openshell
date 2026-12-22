// SPDX-License-Identifier: Apache-2.0

mod auth;
mod controller;
mod interceptor;
mod policy;
#[cfg(test)]
mod tests;

use anyhow::{Context, Result};
use clap::Parser;
use openshell_core::proto::gateway_interceptor::v1::gateway_interceptor_server::GatewayInterceptorServer;
use std::{
    collections::HashSet,
    net::SocketAddr,
    path::PathBuf,
    sync::{Arc, RwLock},
    time::Instant,
};
use tonic::transport::{Identity, Server, ServerTlsConfig};

#[derive(Clone, Parser)]
struct Config {
    #[arg(long, default_value = "0.0.0.0:18081")]
    listen: SocketAddr,
    #[arg(long, default_value = "openshell")]
    namespace: String,
    #[arg(long, default_value = "openshell")]
    gateway_id: String,
    #[arg(long, default_value = "openshell-sandbox")]
    sandbox_account: String,
    #[arg(long, default_value = "cluster.local")]
    trust_domain: String,
    #[arg(long, default_value = "istio-system")]
    istio_namespace: String,
    #[arg(long)]
    gateway_public_key: Option<PathBuf>,
    #[arg(long)]
    tls_cert: Option<PathBuf>,
    #[arg(long)]
    tls_key: Option<PathBuf>,
    #[arg(long)]
    generate_tls_dir: Option<PathBuf>,
}
impl Config {
    fn principal(&self) -> String {
        format!(
            "{}/ns/{}/sa/{}",
            self.trust_domain, self.namespace, self.sandbox_account
        )
    }
}
#[derive(Default)]
struct State {
    checked: Option<Instant>,
    names: HashSet<String>,
}

#[tokio::main]
async fn main() -> Result<()> {
    openshell_crypto::tls::ensure_default_provider();
    let config = Arc::new(Config::parse());
    anyhow::ensure!(
        config.namespace == "openshell",
        "Example admission protection is scoped to the openshell namespace"
    );
    if let Some(dir) = &config.generate_tls_dir {
        std::fs::create_dir_all(dir)?;
        let key = openshell_crypto::pki::generate_simple_self_signed(vec![
            format!("istio-ambient.{}.svc.cluster.local", config.namespace),
            format!("istio-ambient.{}.svc", config.namespace),
            "localhost".into(),
        ])?;
        std::fs::write(dir.join("tls.crt"), key.cert.pem())?;
        let path = dir.join("tls.key");
        let mut options = std::fs::OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        use std::io::Write;
        options
            .open(path)?
            .write_all(key.key_pair.serialize_pem()?.as_bytes())?;
        return Ok(());
    }
    let public = std::fs::read(
        config
            .gateway_public_key
            .as_ref()
            .context("--gateway-public-key required")?,
    )?;
    let cert = std::fs::read(config.tls_cert.as_ref().context("--tls-cert required")?)?;
    let key = std::fs::read(config.tls_key.as_ref().context("--tls-key required")?)?;
    let auth = auth::Auth::new(&public, &config.gateway_id)?;
    let state = Arc::new(RwLock::new(State::default()));
    let wake = Arc::new(tokio::sync::Notify::new());
    let controller = Arc::new(controller::Controller {
        client: kube::Client::try_default().await?,
        config: config.clone(),
        state: state.clone(),
        wake: wake.clone(),
    });
    let task = tokio::spawn(controller.clone().run());
    let service = interceptor::Interceptor { auth, state, wake };
    eprintln!(
        "ambient example listening on {} (TLS and gateway JWT required)",
        config.listen
    );
    let result = Server::builder()
        .tcp_nodelay(true)
        .tls_config(ServerTlsConfig::new().identity(Identity::from_pem(cert, key)))?
        .add_service(GatewayInterceptorServer::new(service).max_decoding_message_size(1024 * 1024))
        .serve_with_shutdown(config.listen, shutdown())
        .await;
    task.abort();
    if let Ok(Err(error)) =
        tokio::time::timeout(std::time::Duration::from_secs(5), controller.revoke()).await
    {
        eprintln!("shutdown allowance revocation failed: {error}");
    }
    result?;
    Ok(())
}
async fn shutdown() {
    #[cfg(unix)]
    {
        let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
            .expect("signal registration");
        tokio::select! { _ = tokio::signal::ctrl_c() => {}, _ = term.recv() => {} }
    }
    #[cfg(not(unix))]
    {
        let _ = tokio::signal::ctrl_c().await;
    }
}
