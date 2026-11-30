use projectfs_export::rpc::{Gateway, Request};
use rcgen::{BasicConstraints, CertificateParams, IsCa, Issuer, KeyPair, KeyUsagePurpose};
use std::{sync::Arc, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
};
use tokio_rustls::{
    rustls::{self, pki_types::PrivatePkcs8KeyDer},
    TlsAcceptor,
};

async fn handshake(hostname: &str, expired: bool, trust_ca: bool) -> bool {
    let mut authority = CertificateParams::new(Vec::new()).unwrap();
    authority.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
    authority.key_usages = vec![KeyUsagePurpose::KeyCertSign, KeyUsagePurpose::CrlSign];
    let authority_key = KeyPair::generate().unwrap();
    let authority_cert = authority.self_signed(&authority_key).unwrap();
    let issuer = Issuer::new(authority, authority_key);
    let mut leaf = CertificateParams::new(vec![hostname.to_owned()]).unwrap();
    if expired {
        leaf.not_before = rcgen::date_time_ymd(2000, 1, 1);
        leaf.not_after = rcgen::date_time_ymd(2001, 1, 1);
    }
    let leaf_key = KeyPair::generate().unwrap();
    let leaf_cert = leaf.signed_by(&leaf_key, &issuer).unwrap();
    let config = rustls::ServerConfig::builder()
        .with_no_client_auth()
        .with_single_cert(
            vec![leaf_cert.der().clone()],
            PrivatePkcs8KeyDer::from(leaf_key.serialize_der()).into(),
        )
        .unwrap();
    let acceptor = TlsAcceptor::from(Arc::new(config));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!(
        "https://localhost:{}/fs",
        listener.local_addr().unwrap().port()
    );
    let server = tokio::spawn(async move {
        let (stream, _) = listener.accept().await.unwrap();
        let Ok(mut stream) = acceptor.accept(stream).await else {
            return false;
        };
        let mut headers = Vec::new();
        let mut byte = [0];
        while !headers.ends_with(b"\r\n\r\n") {
            if stream.read_exact(&mut byte).await.is_err() {
                return false;
            }
            headers.push(byte[0]);
            assert!(headers.len() < 8192);
        }
        let headers = String::from_utf8(headers).unwrap().to_ascii_lowercase();
        assert!(headers.contains("authorization: bearer synthetic-token"));
        let size: usize = headers
            .lines()
            .find_map(|line| line.strip_prefix("content-length: "))
            .unwrap()
            .parse()
            .unwrap();
        let mut body = vec![0; size];
        stream.read_exact(&mut body).await.unwrap();
        let request: serde_json::Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(request["op"], "list");
        let body = r#"{"ok":true,"entries":[]}"#;
        let response = format!(
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        );
        stream.write_all(response.as_bytes()).await.unwrap();
        true
    });
    let ca = authority_cert.pem();
    let client = Gateway::with_ca_pem(
        &endpoint,
        "synthetic-token",
        trust_ca.then_some(ca.as_bytes()),
    )
    .unwrap();
    let accepted = client.call(&Request::new("list", "/")).await.is_ok();
    let reached_application = tokio::time::timeout(Duration::from_secs(5), server)
        .await
        .unwrap()
        .unwrap();
    assert_eq!(
        accepted, reached_application,
        "failed TLS must not reach the authenticated gateway"
    );
    accepted
}

#[tokio::test]
async fn organizational_ca_authenticates_the_gateway() {
    assert!(handshake("localhost", false, true).await);
}

#[tokio::test]
async fn organizational_ca_preserves_hostname_verification() {
    assert!(!handshake("wrong.invalid", false, true).await);
}

#[tokio::test]
async fn organizational_ca_preserves_expiry_verification() {
    assert!(!handshake("localhost", true, true).await);
}

#[tokio::test]
async fn an_untrusted_gateway_is_rejected() {
    assert!(!handshake("localhost", false, false).await);
}

#[test]
fn malformed_trust_material_is_rejected_before_connecting() {
    for bundle in [
        b"".as_slice(),
        b"invalid PEM",
        b"-----BEGIN PRIVATE KEY-----",
    ] {
        assert!(
            Gateway::with_ca_pem("https://localhost/fs", "synthetic-token", Some(bundle)).is_err()
        );
    }
}

#[test]
fn oversized_ca_bundle_is_rejected_before_exporter_startup() {
    let mut authority = CertificateParams::new(Vec::new()).unwrap();
    authority.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
    let key = KeyPair::generate().unwrap();
    let pem = authority.self_signed(&key).unwrap().pem();
    let mut bundle = String::new();
    while bundle.len() <= 65_536 {
        bundle.push_str(&pem);
    }
    assert!(Gateway::with_ca_pem(
        "https://localhost/fs",
        "synthetic-token",
        Some(bundle.as_bytes())
    )
    .is_err());
}
