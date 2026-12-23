// SPDX-License-Identifier: Apache-2.0

//! Membership settling for autoscaling, independent of the deployment driver.

use std::collections::BTreeSet;
use std::time::Duration;

use tokio::time::Instant;

/// Let membership refresh and ownership reconciliation observe a departure
/// before authorizing another scale-in. The chart also bounds removal cadence.
const DEFAULT_MEMBERSHIP_SETTLE_TIME: Duration = Duration::from_secs(30);

pub struct MembershipStability<T> {
    members: Option<BTreeSet<T>>,
    changed_at: Option<Instant>,
    settle_time: Duration,
}

impl<T> Default for MembershipStability<T> {
    fn default() -> Self {
        Self::new(DEFAULT_MEMBERSHIP_SETTLE_TIME)
    }
}

impl<T> MembershipStability<T> {
    pub(crate) fn new(settle_time: Duration) -> Self {
        Self {
            members: None,
            changed_at: None,
            settle_time,
        }
    }
}

impl<T: Ord> MembershipStability<T> {
    pub(crate) fn observe(&mut self, members: impl Iterator<Item = T>, now: Instant) -> bool {
        let members = members.collect::<BTreeSet<_>>();
        if self.members.as_ref() != Some(&members) {
            self.members = Some(members);
            self.changed_at = Some(now);
        }
        self.changed_at
            .is_some_and(|changed_at| now.duration_since(changed_at) >= self.settle_time)
    }

    pub(crate) fn reset(&mut self) {
        *self = Self::new(self.settle_time);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn startup_departures_replacements_and_failed_observations_require_settling() {
        let mut membership = MembershipStability::default();
        let now = Instant::now();
        assert!(!membership.observe(["a", "b"].into_iter(), now));
        assert!(!membership.observe(["b", "a"].into_iter(), now + Duration::from_secs(29)));
        let settled = now + DEFAULT_MEMBERSHIP_SETTLE_TIME;
        assert!(membership.observe(["b", "a"].into_iter(), settled));
        // A same-sized replacement must settle too; a count alone misses it.
        assert!(!membership.observe(["a", "c"].into_iter(), settled));
        assert!(membership.observe(
            ["a", "c"].into_iter(),
            settled + DEFAULT_MEMBERSHIP_SETTLE_TIME
        ));
        let departure = settled + DEFAULT_MEMBERSHIP_SETTLE_TIME;
        assert!(!membership.observe(std::iter::once("a"), departure));
        assert!(membership.observe(
            std::iter::once("a"),
            departure + DEFAULT_MEMBERSHIP_SETTLE_TIME
        ));
        membership.reset();
        assert!(!membership.observe(
            std::iter::once("a"),
            departure + DEFAULT_MEMBERSHIP_SETTLE_TIME
        ));
    }

    #[test]
    fn configured_settle_time_survives_reset() {
        for seconds in [0, 5, 90] {
            let delay = Duration::from_secs(seconds);
            let mut membership = MembershipStability::new(delay);
            let now = Instant::now();
            for start in [now, now + Duration::from_mins(2)] {
                membership.reset();
                assert_eq!(
                    membership.observe(std::iter::once("a"), start),
                    seconds == 0
                );
                if seconds > 0 {
                    let before_settled = start + delay - Duration::from_nanos(1);
                    assert!(!membership.observe(std::iter::once("a"), before_settled));
                }
                assert!(membership.observe(std::iter::once("a"), start + delay));
                assert_eq!(
                    membership.observe(std::iter::once("b"), start + delay),
                    seconds == 0,
                );
            }
        }
    }
}
