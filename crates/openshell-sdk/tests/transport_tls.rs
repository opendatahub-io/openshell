// SPDX-License-Identifier: Apache-2.0

use std::sync::Arc;

use openshell_sdk::{AuthConfig, ClientConfig, ClientIdentity, transport::build_channel};
use rcgen::{BasicConstraints, CertificateParams, DnType, ExtendedKeyUsagePurpose, IsCa};

#[tokio::test]
async fn refused_ports_remain_connect_errors_for_both_schemes() {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    drop(listener);
    for scheme in ["http", "https"] {
        let error = build_channel(&ClientConfig::new(format!("{scheme}://{address}")))
            .await
            .unwrap_err();
        assert_eq!(error.code(), "connect", "{error}");
        assert!(!error.to_string().contains("TLS credentials"));
    }
}

#[tokio::test]
async fn malformed_edge_credentials_are_auth_errors() {
    let mut config = ClientConfig::new("https://127.0.0.1:0");
    config.auth = Some(AuthConfig::EdgeJwt("fixture\n".into()));
    let error = openshell_sdk::OpenShellClient::connect(config)
        .await
        .err()
        .unwrap();
    assert_eq!(error.code(), "auth");
}

#[tokio::test]
async fn edge_channel_reports_a_failed_websocket_connection_during_connect() {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let mut config = ClientConfig::new(format!("https://{}", listener.local_addr().unwrap()));
    config.auth = Some(AuthConfig::EdgeJwt("fixture".into()));
    let edge = tokio::spawn(async move {
        let (stream, _) = listener.accept().await.unwrap();
        drop(stream);
    });
    let error = build_channel(&config).await.unwrap_err();
    assert_eq!(error.code(), "connect");
    assert!(!error.is_definitive_transport_error(), "{error}");
    assert!(
        error.to_string().contains("WebSocket connect failed"),
        "{error}"
    );
    edge.await.unwrap();
}

#[tokio::test]
async fn untrusted_edge_certificate_is_a_definitive_tls_error() {
    let identity =
        openshell_crypto::pki::generate_simple_self_signed(vec!["127.0.0.1".into()]).unwrap();
    let server = openshell_crypto::tls::server_builder()
        .with_no_client_auth()
        .with_single_cert(
            vec![identity.cert.der().clone()],
            rustls::pki_types::PrivatePkcs8KeyDer::from(identity.key_pair.serialize_der().unwrap())
                .into(),
        )
        .unwrap();
    let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(server));
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let mut config = ClientConfig::new(format!("https://{}", listener.local_addr().unwrap()));
    config.auth = Some(AuthConfig::EdgeJwt("fixture".into()));
    let edge = tokio::spawn(async move {
        let (stream, _) = listener.accept().await.unwrap();
        assert!(acceptor.accept(stream).await.is_err());
    });
    let error = build_channel(&config).await.unwrap_err();
    assert_eq!(error.code(), "tls", "{error}");
    assert!(error.is_definitive_transport_error(), "{error}");
    assert!(error.to_string().contains("UnknownIssuer"), "{error}");
    edge.await.unwrap();
}

#[tokio::test]
async fn untrusted_client_certificate_is_a_tls_error_with_the_cause() {
    let mut params = CertificateParams::new(Vec::<String>::new()).unwrap();
    params.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
    params
        .distinguished_name
        .push(DnType::CommonName, "trusted gateway CA");
    let ca_key = openshell_crypto::pki::generate_keypair().unwrap();
    let ca = openshell_crypto::pki::self_signed(params, &ca_key).unwrap();
    let key = openshell_crypto::pki::generate_keypair().unwrap();
    let mut params = CertificateParams::new(vec!["localhost".into()]).unwrap();
    params.extended_key_usages = vec![ExtendedKeyUsagePurpose::ServerAuth];
    let certificate = openshell_crypto::pki::signed_by(params, &key, &ca, &ca_key).unwrap();
    let mut roots = rustls::RootCertStore::empty();
    roots.add(ca.der().clone()).unwrap();
    let verifier = rustls::server::WebPkiClientVerifier::builder_with_provider(
        Arc::new(roots),
        openshell_crypto::tls::configuration_provider(),
    )
    .build()
    .unwrap();
    // TLS 1.2 reports client rejection during connect, rather than possibly
    // deferring a TLS 1.3 alert until the first application read.
    let mut server =
        openshell_crypto::tls::server_builder_with_protocol_versions(&[&rustls::version::TLS12])
            .with_client_cert_verifier(verifier)
            .with_single_cert(
                vec![certificate.der().clone()],
                rustls::pki_types::PrivatePkcs8KeyDer::from(key.serialize_der().unwrap()).into(),
            )
            .unwrap();
    server.alpn_protocols = vec![b"h2".to_vec()];
    let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(server));
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let task = tokio::spawn(async move {
        let (stream, _) = listener.accept().await.unwrap();
        assert!(acceptor.accept(stream).await.is_err());
    });
    let rogue = openshell_crypto::pki::generate_simple_self_signed(vec!["client".into()]).unwrap();
    let mut config = ClientConfig::new(format!("https://localhost:{}", address.port()));
    config.ca_cert = Some(ca.pem().into_bytes());
    config.client_identity = Some(ClientIdentity::new(
        rogue.cert.pem().into_bytes(),
        rogue.key_pair.serialize_pem().unwrap().into_bytes(),
    ));
    let error = build_channel(&config).await.unwrap_err();
    assert_eq!(error.code(), "tls", "{error}");
    assert!(error.to_string().contains("UnknownCA"), "{error}");
    assert!(error.to_string().contains("alert"), "{error}");
    task.await.unwrap();
}
