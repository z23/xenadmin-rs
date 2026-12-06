use std::{
    collections::BTreeMap, fmt, io::Read, path::PathBuf, str::FromStr, sync::Arc, time::Duration,
};

use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::pki_types::{CertificateDer, ServerName, UnixTime};
use rustls::{DigitallySignedStruct, SignatureScheme};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use url::Url;
use zeroize::Zeroizing;

use crate::Error;

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(try_from = "String", into = "String")]
pub struct Endpoint(Url);

impl Endpoint {
    pub fn parse(input: &str) -> Result<Self, Error> {
        let input = input.trim();
        let address = if input.parse::<std::net::Ipv6Addr>().is_ok() {
            format!("https://[{input}]")
        } else if input.contains("://") {
            input.to_owned()
        } else {
            format!("https://{input}")
        };
        let mut url = Url::parse(&address).map_err(|_| Error::InvalidEndpoint)?;
        let loopback = match url.host() {
            Some(url::Host::Ipv4(ip)) => ip.is_loopback(),
            Some(url::Host::Ipv6(ip)) => ip.is_loopback(),
            _ => false,
        };
        if url.host_str().is_none()
            || !(url.scheme() == "https" || (url.scheme() == "http" && loopback))
            || !url.username().is_empty()
            || url.password().is_some()
            || url.query().is_some()
            || url.fragment().is_some()
            || !matches!(url.path(), "" | "/" | "/jsonrpc")
        {
            return Err(Error::InvalidEndpoint);
        }
        url.set_path("/");
        Ok(Self(url))
    }

    pub fn as_str(&self) -> &str {
        self.0.as_str()
    }
    pub fn is_https(&self) -> bool {
        self.0.scheme() == "https"
    }
    pub(crate) fn rpc_url(&self) -> Url {
        self.0.join("jsonrpc").expect("validated base URL")
    }
    pub(crate) fn with_ip_host(&self, ip: std::net::IpAddr) -> Result<Self, Error> {
        let mut target = self.0.clone();
        target.set_ip_host(ip).map_err(|_| Error::InvalidEndpoint)?;
        Self::parse(target.as_str())
    }
    pub(crate) fn with_host(&self, address: &str) -> Result<Self, Error> {
        self.rewrite_host(address, false)
    }
    pub(crate) fn with_https_host(&self, address: &str) -> Result<Self, Error> {
        self.rewrite_host(address, true)
    }
    fn rewrite_host(&self, address: &str, force_https_443: bool) -> Result<Self, Error> {
        if same_host(&self.0, address) {
            return Ok(self.clone());
        }
        let mut target = self.0.clone();
        if let Some(ip) = ip_address(address) {
            target.set_ip_host(ip).map_err(|_| Error::InvalidEndpoint)?;
        } else if is_hostname(address) {
            #[allow(clippy::disallowed_methods)]
            target
                .set_host(Some(address))
                .map_err(|_| Error::InvalidEndpoint)?;
        } else {
            return Err(Error::InvalidEndpoint);
        }
        if force_https_443 {
            target
                .set_scheme("https")
                .map_err(|_| Error::InvalidEndpoint)?;
            target
                .set_port(Some(443))
                .map_err(|_| Error::InvalidEndpoint)?;
        }
        let rewritten = Self::parse(target.as_str())?;
        if !same_host(&rewritten.0, address) {
            return Err(Error::InvalidEndpoint);
        }
        Ok(rewritten)
    }
}

fn ip_address(address: &str) -> Option<std::net::IpAddr> {
    if let Ok(ip) = address.parse() {
        return Some(ip);
    }
    address
        .strip_prefix('[')
        .and_then(|rest| rest.strip_suffix(']'))
        .and_then(|inner| inner.parse().ok())
}

fn is_hostname(address: &str) -> bool {
    !address.is_empty()
        && address.len() <= 253
        && !address.contains('/')
        && address
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'-'))
}

fn same_host(url: &Url, address: &str) -> bool {
    let Some(host) = url.host() else {
        return false;
    };
    if let Some(ip) = ip_address(address) {
        return match (host, ip) {
            (url::Host::Ipv4(found), std::net::IpAddr::V4(want)) => found == want,
            (url::Host::Ipv6(found), std::net::IpAddr::V6(want)) => found == want,
            _ => false,
        };
    }
    matches!(host, url::Host::Domain(name) if name.eq_ignore_ascii_case(address))
}

impl TryFrom<String> for Endpoint {
    type Error = Error;
    fn try_from(value: String) -> Result<Self, Error> {
        Self::parse(&value)
    }
}
impl From<Endpoint> for String {
    fn from(value: Endpoint) -> String {
        value.0.into()
    }
}
impl fmt::Display for Endpoint {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.0.fmt(f)
    }
}

#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(try_from = "String", into = "String")]
pub struct CertificateFingerprint([u8; 32]);

impl FromStr for CertificateFingerprint {
    type Err = Error;
    fn from_str(value: &str) -> Result<Self, Error> {
        let value: String = value
            .trim()
            .chars()
            .filter(|c| *c != ':' && *c != ' ')
            .collect();
        if value.len() != 64 || !value.is_ascii() {
            return Err(Error::InvalidFingerprint);
        }
        let mut bytes = [0; 32];
        for (i, byte) in bytes.iter_mut().enumerate() {
            *byte = u8::from_str_radix(&value[i * 2..i * 2 + 2], 16)
                .map_err(|_| Error::InvalidFingerprint)?;
        }
        Ok(Self(bytes))
    }
}
impl TryFrom<String> for CertificateFingerprint {
    type Error = Error;
    fn try_from(value: String) -> Result<Self, Error> {
        value.parse()
    }
}
impl From<CertificateFingerprint> for String {
    fn from(value: CertificateFingerprint) -> Self {
        value.to_string()
    }
}
impl fmt::Display for CertificateFingerprint {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        for byte in self.0 {
            write!(f, "{byte:02x}")?;
        }
        Ok(())
    }
}
impl fmt::Debug for CertificateFingerprint {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        fmt::Display::fmt(self, f)
    }
}

pub struct Credentials {
    pub(crate) username: String,
    pub(crate) password: Zeroizing<String>,
}
impl Credentials {
    pub fn new(username: String, password: String) -> Self {
        Self {
            username,
            password: Zeroizing::new(password),
        }
    }
}
impl fmt::Debug for Credentials {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("Credentials([redacted])")
    }
}

#[derive(Clone, Debug)]
pub struct ConnectionOptions {
    pub endpoint: Endpoint,
    pub proxy: crate::ProxyConfiguration,
    pub(crate) proxy_environment: crate::connection_proxy::Environment,
    pub(crate) proxy_credentials: Option<(crate::ProxyEndpoint, Arc<crate::ProxyCredentials>)>,
    pub ca_certificate: Option<PathBuf>,
    pub certificate_fingerprint: Option<CertificateFingerprint>,
    /// Skip certificate identity/validity checks for this connection and its discovered endpoints.
    /// Overrides pins and custom CA settings; HTTPS and handshake signatures remain enabled.
    pub accept_invalid_certificates: bool,
    pub read_only: bool,
    pub request_timeout: Duration,
    /// How long a cross-pool move waits for XAPI to remove the source VM, its attachments
    /// and its disks after the migration task has reported success.
    pub cross_pool_cleanup_wait: Duration,
    /// How long a reviewed host reboot or toolstack restart waits for the host to come back
    /// with a newer start marker before its outcome is left unknown.
    pub host_restart_wait: Duration,
    /// How often a ready session compares the host records of its inventory with a direct
    /// read of them. Host records that differ at two checks running mean the event stream
    /// is not keeping the inventory current, and the inventory is then read again in
    /// full. Zero switches the check off.
    pub inventory_check_interval: Duration,
    pub expected_pool: Option<crate::PoolId>,
    pub fallback_endpoints: Vec<Endpoint>,
    additional_pins: BTreeMap<String, CertificateFingerprint>,
}
impl ConnectionOptions {
    pub fn new(endpoint: Endpoint) -> Self {
        Self {
            endpoint,
            proxy: Default::default(),
            proxy_environment: crate::connection_proxy::Environment::capture(),
            proxy_credentials: None,
            ca_certificate: None,
            certificate_fingerprint: None,
            accept_invalid_certificates: false,
            read_only: false,
            request_timeout: Duration::from_secs(45),
            cross_pool_cleanup_wait: Duration::from_secs(60),
            host_restart_wait: Duration::from_secs(600),
            inventory_check_interval: Duration::from_secs(60),
            expected_pool: None,
            fallback_endpoints: Vec::new(),
            additional_pins: BTreeMap::new(),
        }
    }

    pub fn add_host_certificate(
        &mut self,
        endpoint: Endpoint,
        fingerprint: CertificateFingerprint,
    ) {
        self.additional_pins
            .insert(endpoint.to_string(), fingerprint);
    }
    pub fn add_host_certificates(&mut self, entries: &str) -> Result<(), Error> {
        for entry in entries
            .lines()
            .map(str::trim)
            .filter(|line| !line.is_empty())
        {
            let (endpoint, fingerprint) =
                entry.split_once('=').ok_or(Error::InvalidHostCertificate)?;
            self.add_host_certificate(
                Endpoint::parse(endpoint.trim())?,
                fingerprint.trim().parse()?,
            );
        }
        Ok(())
    }
    pub fn host_certificates(&self) -> BTreeMap<String, CertificateFingerprint> {
        let mut pins = self.additional_pins.clone();
        if let Some(pin) = &self.certificate_fingerprint {
            pins.insert(self.endpoint.to_string(), pin.clone());
        }
        pins
    }

    pub(crate) fn authority_key(&self, credentials: &Credentials, salt: &[u8]) -> [u8; 32] {
        let mut digest = Sha256::new();
        let mut field = |value: &[u8]| {
            digest.update((value.len() as u64).to_be_bytes());
            digest.update(value);
        };
        field(salt);
        field(credentials.username.as_bytes());
        field(credentials.password.as_bytes());
        field(&self.proxy_authority());
        field(&[
            u8::from(self.read_only),
            u8::from(self.accept_invalid_certificates),
        ]);
        if !self.accept_invalid_certificates {
            if let Some(path) = &self.ca_certificate {
                field(path.as_os_str().as_encoded_bytes());
                if let Ok(file) = std::fs::File::open(path) {
                    let mut pem = Vec::new();
                    if file.take(1024 * 1024 + 1).read_to_end(&mut pem).is_ok() {
                        field(&pem);
                    }
                }
            }
            for (endpoint, pin) in self.host_certificates() {
                field(endpoint.as_bytes());
                field(&pin.0);
            }
        }
        digest.finalize().into()
    }

    pub(crate) fn for_endpoint(&self, endpoint: Endpoint) -> Result<Self, Error> {
        if self.endpoint.is_https() && !endpoint.is_https() {
            return Err(Error::InvalidEndpoint);
        }
        let mut options = self.clone();
        if let Some(fingerprint) = &self.certificate_fingerprint {
            options
                .additional_pins
                .insert(self.endpoint.to_string(), fingerprint.clone());
        }
        if endpoint.as_str() != self.endpoint.as_str() {
            options.certificate_fingerprint =
                options.additional_pins.get(endpoint.as_str()).cloned();
        }
        options.endpoint = endpoint;
        Ok(options)
    }
    pub(crate) fn client(&self) -> Result<reqwest::Client, Error> {
        self.client_with_peer_identity(None)
    }
    pub(crate) fn client_with_peer_identity(
        &self,
        identity: Option<&CertificateFingerprint>,
    ) -> Result<reqwest::Client, Error> {
        let _ = rustls::crypto::ring::default_provider().install_default();
        let mut builder = reqwest::Client::builder()
            .retry(reqwest::retry::never())
            .redirect(reqwest::redirect::Policy::none())
            .connect_timeout(Duration::from_secs(10))
            .timeout(self.request_timeout)
            .user_agent(concat!("xenadmin-rs/", env!("CARGO_PKG_VERSION")));
        builder = builder.use_preconfigured_tls(self.tls_config_with_peer_identity(identity)?);
        self.apply_proxy(builder)?
            .build()
            .map_err(|_| Error::Transport)
    }

    pub(crate) fn tls_config(&self) -> Result<rustls::ClientConfig, Error> {
        self.tls_config_with_peer_identity(None)
    }
    fn tls_config_with_peer_identity(
        &self,
        identity: Option<&CertificateFingerprint>,
    ) -> Result<rustls::ClientConfig, Error> {
        let _ = rustls::crypto::ring::default_provider().install_default();
        let verifier: Arc<dyn ServerCertVerifier> = if self.accept_invalid_certificates {
            Arc::new(CertificateVerifier::Unverified)
        } else if let Some(fingerprint) = &self.certificate_fingerprint {
            Arc::new(CertificateVerifier::Pinned(fingerprint.clone()))
        } else {
            crate::certificate_inspection::ca_verifier(self)?
        };
        let verifier = match identity {
            Some(expected) => Arc::new(HostIdentityVerifier {
                base: verifier,
                expected: expected.clone(),
            }) as Arc<dyn ServerCertVerifier>,
            None => verifier,
        };
        Ok(rustls::ClientConfig::builder()
            .dangerous()
            .with_custom_certificate_verifier(verifier)
            .with_no_client_auth())
    }
}

#[derive(Debug)]
enum CertificateVerifier {
    Pinned(CertificateFingerprint),
    Unverified,
}
impl ServerCertVerifier for CertificateVerifier {
    fn verify_server_cert(
        &self,
        cert: &CertificateDer<'_>,
        _: &[CertificateDer<'_>],
        _: &ServerName<'_>,
        _: &[u8],
        _: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        if match self {
            Self::Unverified => true,
            Self::Pinned(fingerprint) => Sha256::digest(cert.as_ref()).as_slice() == fingerprint.0,
        } {
            Ok(ServerCertVerified::assertion())
        } else {
            Err(rustls::Error::InvalidCertificate(
                rustls::CertificateError::ApplicationVerificationFailure,
            ))
        }
    }
    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls12_signature(
            message,
            cert,
            dss,
            &rustls::crypto::ring::default_provider().signature_verification_algorithms,
        )
    }
    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls13_signature(
            message,
            cert,
            dss,
            &rustls::crypto::ring::default_provider().signature_verification_algorithms,
        )
    }
    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        rustls::crypto::ring::default_provider()
            .signature_verification_algorithms
            .supported_schemes()
    }
}

#[derive(Debug)]
struct HostIdentityVerifier {
    base: Arc<dyn ServerCertVerifier>,
    expected: CertificateFingerprint,
}
impl ServerCertVerifier for HostIdentityVerifier {
    fn verify_server_cert(
        &self,
        cert: &CertificateDer<'_>,
        intermediates: &[CertificateDer<'_>],
        server_name: &ServerName<'_>,
        ocsp: &[u8],
        now: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        let verified = self
            .base
            .verify_server_cert(cert, intermediates, server_name, ocsp, now)?;
        if Sha256::digest(cert.as_ref()).as_slice() != self.expected.0 {
            return Err(rustls::Error::InvalidCertificate(
                rustls::CertificateError::ApplicationVerificationFailure,
            ));
        }
        Ok(verified)
    }
    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        self.base.verify_tls12_signature(message, cert, dss)
    }
    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        self.base.verify_tls13_signature(message, cert, dss)
    }
    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.base.supported_verify_schemes()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn certificate_pins_are_scoped_to_the_exact_endpoint() {
        let mut options = ConnectionOptions::new(Endpoint::parse("https://first.example").unwrap());
        options.certificate_fingerprint = Some("aa".repeat(32).parse().unwrap());
        options
            .add_host_certificates(&format!("https://second.example={}\n", "bb".repeat(32)))
            .unwrap();
        assert!(
            options
                .for_endpoint(Endpoint::parse("https://third.example").unwrap())
                .unwrap()
                .certificate_fingerprint
                .is_none()
        );
        assert!(
            options
                .for_endpoint(Endpoint::parse("https://first.example:444").unwrap())
                .unwrap()
                .certificate_fingerprint
                .is_none()
        );
        assert_eq!(
            options
                .for_endpoint(Endpoint::parse("https://second.example").unwrap())
                .unwrap()
                .certificate_fingerprint
                .unwrap()
                .to_string(),
            "bb".repeat(32)
        );
    }
    #[test]
    fn original_member_pin_survives_coordinator_redirect_and_console_return() {
        let member = Endpoint::parse("https://member.example").unwrap();
        let coordinator = Endpoint::parse("https://coordinator.example").unwrap();
        let mut options = ConnectionOptions::new(member.clone());
        options.certificate_fingerprint = Some("aa".repeat(32).parse().unwrap());
        options.add_host_certificate(coordinator.clone(), "bb".repeat(32).parse().unwrap());
        let redirected = options.for_endpoint(coordinator).unwrap();
        assert_eq!(
            redirected.certificate_fingerprint.unwrap(),
            "bb".repeat(32).parse().unwrap()
        );
        let returned = options
            .for_endpoint(Endpoint::parse("https://coordinator.example").unwrap())
            .unwrap()
            .for_endpoint(member)
            .unwrap();
        assert_eq!(
            returned.certificate_fingerprint.unwrap(),
            "aa".repeat(32).parse().unwrap()
        );
        assert!(!returned.accept_invalid_certificates);
    }
    #[test]
    fn for_endpoint_refuses_https_to_http_downgrade_even_on_loopback() {
        let https = ConnectionOptions::new(Endpoint::parse("https://127.0.0.1:4443").unwrap());
        for cleartext in ["http://127.0.0.1:8080", "http://[::1]:8080"] {
            let Err(err) = https.for_endpoint(Endpoint::parse(cleartext).unwrap()) else {
                panic!("cleartext downgrade must be refused: {cleartext}");
            };
            assert!(matches!(err, Error::InvalidEndpoint), "{cleartext}: {err}");
        }
        let loopback_http =
            ConnectionOptions::new(Endpoint::parse("http://127.0.0.1:8080").unwrap());
        assert!(
            loopback_http
                .for_endpoint(Endpoint::parse("http://127.0.0.1:8081").unwrap())
                .is_ok()
        );
    }
    #[test]
    fn endpoints_reject_embedded_secrets_and_remote_plaintext() {
        for value in [
            "https://root:secret@host",
            "http://host",
            "https://host/?session_id=secret",
            "https://host/#fragment",
            "https://host/other",
        ] {
            assert!(Endpoint::parse(value).is_err(), "{value}");
        }
        assert_eq!(Endpoint::parse("host").unwrap().as_str(), "https://host/");
        assert!(Endpoint::parse("http://127.0.0.1:1234").is_ok());
    }
    #[test]
    fn credentials_debug_never_exposes_passwords() {
        let value = Credentials::new("operator".into(), "do-not-print".into());
        assert_eq!(format!("{value:?}"), "Credentials([redacted])");
    }
    #[test]
    fn endpoint_with_host_keeps_requested_address_and_rejects_ambiguous_forms() {
        let base = Endpoint::parse("https://coordinator.example:8443").unwrap();
        assert_eq!(
            base.with_host("fd00::10").unwrap().as_str(),
            "https://[fd00::10]:8443/"
        );
        assert_eq!(
            base.with_host("[fd00::10]").unwrap().as_str(),
            "https://[fd00::10]:8443/"
        );
        assert_eq!(
            base.with_host("Member.Example").unwrap().as_str(),
            "https://member.example:8443/"
        );
        assert_eq!(
            base.with_https_host("fd00::10").unwrap().as_str(),
            "https://[fd00::10]/"
        );
        assert_eq!(
            base.with_https_host("coordinator.example")
                .unwrap()
                .as_str(),
            "https://coordinator.example:8443/"
        );
        for bad in ["127.1", "2130706433", "0x7f000001", "bad/host", ""] {
            assert!(base.with_host(bad).is_err(), "{bad}");
            assert!(base.with_https_host(bad).is_err(), "{bad}");
        }
    }
}
