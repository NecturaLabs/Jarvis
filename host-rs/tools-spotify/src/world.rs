//! What the operations need of the computer: time, sleep and chance. A test answers for them.

use jarvis_tools_web::wire::Later;

pub trait World: Send + Sync {
    /// Seconds that only go forward.
    fn now(&self) -> Later<'_, f64>;
    /// Seconds since 1970.
    fn wall(&self) -> Later<'_, f64>;
    fn sleep(&self, seconds: f64) -> Later<'_, ()>;
    /// `count` different numbers below `below`, in random order.
    fn sample(&self, below: usize, count: usize) -> Later<'_, Vec<usize>>;
}

/// The computer itself.
pub struct Computer {
    started: tokio::time::Instant,
}

impl Default for Computer {
    fn default() -> Self {
        Self {
            started: tokio::time::Instant::now(),
        }
    }
}

impl World for Computer {
    fn now(&self) -> Later<'_, f64> {
        Box::pin(async { self.started.elapsed().as_secs_f64() })
    }

    fn wall(&self) -> Later<'_, f64> {
        let since = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH);
        Box::pin(async move { since.map_or(0.0, |since| since.as_secs_f64()) })
    }

    fn sleep(&self, seconds: f64) -> Later<'_, ()> {
        Box::pin(tokio::time::sleep(crate::facts::seconds(seconds)))
    }

    fn sample(&self, below: usize, count: usize) -> Later<'_, Vec<usize>> {
        let mut left: Vec<usize> = (0..below).collect();
        let drawn = (0..count.min(below)).map(|_| left.swap_remove(random_below(left.len())));
        let drawn = drawn.collect();
        Box::pin(async move { drawn })
    }
}

/// A number below `below` from the system's entropy, each as likely as the others.
fn random_below(below: usize) -> usize {
    let below = u64::try_from(below.max(1)).unwrap_or(u64::MAX);
    let fair = u64::MAX - u64::MAX % below;
    loop {
        // Without entropy the order is a fixed one, which hurts nobody.
        let drawn = getrandom::u64().unwrap_or(0);
        if drawn < fair {
            return usize::try_from(drawn % below).unwrap_or(0);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn a_sample_has_different_numbers_and_no_more_than_there_are() {
        let computer = Computer::default();
        let mut all = computer.sample(5, 9).await;
        all.sort_unstable();
        assert_eq!(all, [0, 1, 2, 3, 4]);
        assert_eq!(computer.sample(1000, 3).await.len(), 3);
        assert!(computer.sample(0, 3).await.is_empty());
    }
}
