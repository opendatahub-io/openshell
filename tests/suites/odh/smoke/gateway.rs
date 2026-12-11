// SPDX-License-Identifier: Apache-2.0

//! Gateway reachability and health checks (ODH/RHOAI-specific).

use std::time::Duration;

use testkit::Context;

/// The installed CLI reports the selected downstream gateway connected.
#[testkit::test]
async fn test_reachable(cx: &mut Context) -> testkit::Result {
    let cli = cx.cli_handle();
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
