// SPDX-License-Identifier: Apache-2.0

//! Gateway reachability and health checks (ODH/RHOAI-specific).

use std::time::Duration;

use testkit::{Cli, Gateway};

/// The installed CLI reports the selected downstream gateway connected.
#[tokio::test]
async fn test_reachable() -> testkit::Result {
    let cli = Cli::from_env(&Gateway::from_env()?);
    let check =
        || testkit::with_deadline("CLI status", Duration::from_secs(15), cli.check_connected());
    for _ in 0..14 {
        if check().await.is_ok() {
            return Ok(());
        }
        tokio::time::sleep(Duration::from_secs(2)).await;
    }
    check().await
}
