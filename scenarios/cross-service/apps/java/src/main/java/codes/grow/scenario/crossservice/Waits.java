package codes.grow.scenario.crossservice;

import java.time.Duration;
import java.util.function.Function;

/**
 * Outer retry around the SDK {@code waitFor*} helpers. Those already poll, but stop at the first
 * non-retryable error (for example "stream not found" before the first record arrives); this keeps
 * calling them with the remaining budget until the overall deadline.
 */
public final class Waits {

  /** A clock in nanoseconds (tests replace it). */
  @FunctionalInterface
  public interface Clock {
    /**
     * Current time.
     *
     * @return nanoseconds
     */
    long nanoTime();
  }

  /** A sleeper (tests replace it). */
  @FunctionalInterface
  public interface Sleeper {
    /**
     * Pauses.
     *
     * @param d duration
     * @throws InterruptedException when interrupted
     */
    void sleep(Duration d) throws InterruptedException;
  }

  private Waits() {}

  /**
   * Calls {@code attempt} with the remaining budget until it returns, retrying after any runtime
   * error until {@code timeout} has passed.
   *
   * @param <T> result type
   * @param timeout overall budget
   * @param interval pause after a failed attempt
   * @param attempt receives the remaining budget
   * @return the first result
   * @throws RuntimeException the last error once the budget is used up
   */
  public static <T> T until(Duration timeout, Duration interval, Function<Duration, T> attempt) {
    return until(
        timeout, interval, attempt, System::nanoTime, d -> Thread.sleep(d.toMillis()));
  }

  /**
   * {@link #until(Duration, Duration, Function)} with an explicit clock and sleeper.
   *
   * @param <T> result type
   * @param timeout overall budget
   * @param interval pause after a failed attempt
   * @param attempt receives the remaining budget
   * @param clock clock
   * @param sleeper sleeper
   * @return the first result
   */
  public static <T> T until(
      Duration timeout,
      Duration interval,
      Function<Duration, T> attempt,
      Clock clock,
      Sleeper sleeper) {
    long deadline = clock.nanoTime() + timeout.toNanos();
    while (true) {
      long left = deadline - clock.nanoTime();
      Duration budget = Duration.ofNanos(Math.max(left, interval.toNanos()));
      try {
        return attempt.apply(budget);
      } catch (RuntimeException e) {
        left = deadline - clock.nanoTime();
        if (left <= 0) {
          throw e;
        }
        try {
          sleeper.sleep(Duration.ofNanos(Math.min(left, interval.toNanos())));
        } catch (InterruptedException ie) {
          Thread.currentThread().interrupt();
          throw e;
        }
      }
    }
  }
}
