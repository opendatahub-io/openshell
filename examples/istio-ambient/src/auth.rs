// SPDX-License-Identifier: Apache-2.0

use jsonwebtoken::{Algorithm, DecodingKey, Validation, decode_header};
use openshell_extension_core::{
    EXTENSION_JWT_TYP, ExtensionCallerKind, ExtensionJwtClaims, MAX_EXTENSION_TOKEN_TTL,
};
use std::time::{SystemTime, UNIX_EPOCH};
use tonic::{Request, Status};

pub const AUDIENCE: &str = "urn:openshell:extension:interceptor:istio-ambient";

pub struct Auth {
    key: DecodingKey,
    issuer: String,
}

impl Auth {
    pub fn new(public_pem: &[u8], gateway: &str) -> anyhow::Result<Self> {
        Ok(Self {
            key: DecodingKey::from_ed_pem(public_pem)?,
            issuer: format!("openshell-gateway:{gateway}"),
        })
    }

    pub fn check<T>(&self, request: &Request<T>) -> Result<(), Status> {
        let token = request
            .metadata()
            .get("authorization")
            .and_then(|v| v.to_str().ok())
            .and_then(|s| s.strip_prefix("Bearer "))
            .ok_or_else(|| Status::unauthenticated("extension bearer required"))?;
        self.verify(token)
            .map_err(|_| Status::unauthenticated("invalid extension credential"))
    }

    fn verify(&self, token: &str) -> anyhow::Result<()> {
        let header = decode_header(token)?;
        anyhow::ensure!(
            header.alg == Algorithm::EdDSA && header.typ.as_deref() == Some(EXTENSION_JWT_TYP),
            "wrong token type"
        );
        let mut validation = Validation::new(Algorithm::EdDSA);
        validation.leeway = 0;
        validation.set_audience(&[AUDIENCE]);
        validation.set_issuer(&[&self.issuer]);
        validation.set_required_spec_claims(&["exp", "iat", "iss", "aud", "sub"]);
        let claims =
            openshell_crypto::jwt::decode::<ExtensionJwtClaims>(token, &self.key, &validation)?
                .claims;
        let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs() as i64;
        anyhow::ensure!(
            claims.caller_kind == ExtensionCallerKind::Gateway && claims.sandbox_id.is_none(),
            "wrong caller"
        );
        anyhow::ensure!(
            claims.sub == self.issuer
                && claims.iat <= now + 5
                && claims.exp > claims.iat
                && claims.exp - claims.iat <= MAX_EXTENSION_TOKEN_TTL.as_secs() as i64,
            "invalid token lifetime or subject"
        );
        Ok(())
    }
}
