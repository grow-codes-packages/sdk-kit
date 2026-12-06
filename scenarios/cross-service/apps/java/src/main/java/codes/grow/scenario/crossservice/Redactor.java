package codes.grow.scenario.crossservice;

import java.util.ArrayList;
import java.util.Collection;
import java.util.Comparator;
import java.util.List;

/**
 * Replaces known secret values (the OpenBao token, the OpenObserve password, their Basic auth form)
 * in text that may be printed, such as SDK error messages.
 */
public final class Redactor {

  /** Replacement text. */
  public static final String MASK = "[REDACTED]";

  private final List<String> secrets;

  /**
   * Creates a redactor.
   *
   * @param secrets secret values (null and values shorter than 4 characters are ignored)
   */
  public Redactor(Collection<String> secrets) {
    List<String> s = new ArrayList<>();
    for (String v : secrets) {
      if (v != null && v.length() >= 4) {
        s.add(v);
      }
    }
    // longest first, so a secret that contains another is masked as a whole
    s.sort(Comparator.comparingInt(String::length).reversed());
    this.secrets = List.copyOf(s);
  }

  /**
   * Masks every known secret in {@code text}.
   *
   * @param text text (null gives "")
   * @return the masked text
   */
  public String redact(String text) {
    if (text == null) {
      return "";
    }
    String out = text;
    for (String s : secrets) {
      out = out.replace(s, MASK);
    }
    return out;
  }
}
