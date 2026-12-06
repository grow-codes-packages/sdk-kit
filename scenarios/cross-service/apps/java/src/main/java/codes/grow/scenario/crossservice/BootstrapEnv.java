package codes.grow.scenario.crossservice;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;

/**
 * The {@code /bootstrap/env} file the scenario bootstrap writes: {@code KEY=value} lines with the
 * OpenBao root token and the OpenObserve credentials. Blank lines and {@code #} comments are
 * skipped, an {@code export } prefix is allowed and a value may be wrapped in single or double
 * quotes. Values are secrets: this class never prints them.
 */
public final class BootstrapEnv {

  /** Default location of the file inside the app container. */
  public static final Path DEFAULT_PATH = Path.of("/bootstrap/env");

  private final Map<String, String> values;

  private BootstrapEnv(Map<String, String> values) {
    this.values = Collections.unmodifiableMap(values);
  }

  /**
   * Parses the file content.
   *
   * @param lines file lines
   * @return the parsed values (later keys win)
   */
  public static BootstrapEnv parse(List<String> lines) {
    Map<String, String> out = new LinkedHashMap<>();
    for (String raw : lines) {
      String line = raw.strip();
      if (line.isEmpty() || line.startsWith("#")) {
        continue;
      }
      if (line.startsWith("export ")) {
        line = line.substring("export ".length()).strip();
      }
      int eq = line.indexOf('=');
      if (eq <= 0) {
        continue;
      }
      String key = line.substring(0, eq).strip();
      String value = line.substring(eq + 1).strip();
      if (value.length() >= 2
          && ((value.startsWith("\"") && value.endsWith("\""))
              || (value.startsWith("'") && value.endsWith("'")))) {
        value = value.substring(1, value.length() - 1);
      }
      out.put(key, value);
    }
    return new BootstrapEnv(out);
  }

  /**
   * Reads the file, waiting up to {@code wait} for it to appear (the bootstrap writes it once).
   *
   * @param path file path
   * @param wait how long to wait for a missing file
   * @return the parsed values
   * @throws IOException when the file cannot be read or does not appear in time
   */
  public static BootstrapEnv read(Path path, Duration wait) throws IOException {
    long deadline = System.nanoTime() + wait.toNanos();
    while (!Files.isReadable(path)) {
      if (System.nanoTime() >= deadline) {
        throw new IOException("bootstrap env file " + path + " not found");
      }
      try {
        Thread.sleep(500);
      } catch (InterruptedException e) {
        Thread.currentThread().interrupt();
        throw new IOException("interrupted while waiting for " + path, e);
      }
    }
    return parse(Files.readAllLines(path, StandardCharsets.UTF_8));
  }

  /** An empty instance (no file). */
  public static BootstrapEnv empty() {
    return new BootstrapEnv(new LinkedHashMap<>());
  }

  /**
   * A value from the file.
   *
   * @param key variable name
   * @return the non-empty value, if present
   */
  public Optional<String> get(String key) {
    String v = values.get(key);
    return v == null || v.isEmpty() ? Optional.empty() : Optional.of(v);
  }

  /**
   * A value from the file, else from the process environment.
   *
   * @param key variable name
   * @param env process environment
   * @return the non-empty value, if present
   */
  public Optional<String> getOrEnv(String key, Map<String, String> env) {
    return get(key).or(() -> Optional.ofNullable(env.get(key)).filter(v -> !v.isEmpty()));
  }

  /**
   * Variable names in the file (never the values).
   *
   * @return names
   */
  public java.util.Set<String> keys() {
    return values.keySet();
  }

  @Override
  public String toString() {
    return "BootstrapEnv" + values.keySet();
  }
}
