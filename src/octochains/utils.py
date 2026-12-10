import json
import re
import logging
from bisect import bisect_right
from pydantic import BaseModel, ValidationError


# Trailing-comma repair: ",}" / ", ]" -> "}" / "]".
_TRAILING_COMMA_RE = re.compile(r',\s*([\]}])')
# Opening of a markdown fence that directly wraps a JSON object.
_FENCE_OPEN_RE = re.compile(r'```(?:json)?\s*\{')
# A closing brace followed by a closing fence.
_FENCE_CLOSE_RE = re.compile(r'\}\s*```')

# Hard limits on what the JSON extractor will process. Each failed decode
# attempt costs time proportional to its offset in the text (the stdlib
# computes line/column numbers for the error), so the worst case is roughly
# MAX_JSON_CANDIDATES * MAX_JSON_INPUT_CHARS. Real LLM answers sit far below
# both; raise them on the module if an integration genuinely needs more.
MAX_JSON_INPUT_CHARS = 1_000_000
MAX_JSON_CANDIDATES = 1_000


def _find_fenced_json(text: str):
    r"""
    Linear-time equivalent of
    ``re.search(r'```(?:json)?\s*(\{.*?\})\s*```', text, re.DOTALL).group(1)``.

    The regex form is quadratic on text with many unclosed fences, because
    the lazy ``.*?`` rescans to the end of the input from every opening.
    Here all closing positions are collected once and each opening is
    matched to the nearest one with a bisect.
    """
    closes = [m.start() for m in _FENCE_CLOSE_RE.finditer(text)]
    if not closes:
        return None
    last_close = closes[-1]

    pos = text.find('```')
    while pos != -1:
        m = _FENCE_OPEN_RE.match(text, pos)
        if m:
            brace = m.end() - 1
            if brace >= last_close:
                return None
            close = closes[bisect_right(closes, brace)]
            return text[brace:close + 1]
        pos = text.find('```', pos + 1)
    return None


def _scan_for_json(text: str) -> str:
    r"""
    Return the first substring starting at a '{' that decodes as JSON,
    trying the raw text first and then a trailing-comma-repaired version
    at each candidate position.

    The repair is applied once to the whole text rather than to every
    suffix (which made this quadratic). That is equivalent: a match of
    ``,\s*[\]}]`` can never span a '{', so the matches inside a suffix that
    starts at '{' are exactly the whole-text matches at or after it. Each
    candidate's offset into the repaired text is found by bisecting over
    the removed spans.
    """
    decoder = json.JSONDecoder()

    removed_starts = []  # start of each removed span in the original text
    removed_before = []  # total chars removed up to and including that span
    total_removed = 0
    for m in _TRAILING_COMMA_RE.finditer(text):
        removed_starts.append(m.start())
        total_removed += m.end() - m.start() - 1  # keep the bracket
        removed_before.append(total_removed)
    repaired = _TRAILING_COMMA_RE.sub(r'\1', text) if removed_starts else text

    search_pos = 0
    attempts = 0
    while True:
        start_idx = text.find('{', search_pos)
        if start_idx == -1:
            logging.error("Failed to find JSON block in LLM response.")
            raise ValueError("No valid JSON structure detected in the response.")

        attempts += 1
        if attempts > MAX_JSON_CANDIDATES:
            logging.error("Gave up looking for JSON after %d candidate positions.", MAX_JSON_CANDIDATES)
            raise ValueError("No valid JSON structure detected in the response.")

        try:
            _, end_idx = decoder.raw_decode(text, start_idx)
            return text[start_idx:end_idx]
        except json.JSONDecodeError:
            pass
        except RecursionError:
            # Nesting deeper than the interpreter allows is never a real
            # model answer; every later '{' inside it would hit the same
            # wall, so stop here instead of rescanning it per candidate.
            logging.error("JSON nesting too deep in LLM response.")
            raise ValueError("JSON structure in the response is nested too deeply.")

        if removed_starts:
            k = bisect_right(removed_starts, start_idx)
            mapped_idx = start_idx - (removed_before[k - 1] if k else 0)
            try:
                data, _ = decoder.raw_decode(repaired, mapped_idx)
                return json.dumps(data)
            except json.JSONDecodeError:
                pass
            except RecursionError:
                logging.error("JSON nesting too deep in LLM response.")
                raise ValueError("JSON structure in the response is nested too deeply.")

        search_pos = start_idx + 1


def parse_and_validate_json(raw_text: str, target_class):
    """
    1. Removes LLM 'thinking' traces (e.g., <think> tags).
    2. Safely extracts JSON — checks for a markdown ```json block first,
       then falls back to scanning for the first substring that is
       structurally valid JSON (with trailing-comma repair attempted at
       each candidate position, before moving to the next).
    3. Auto-repairs common LLM syntax errors (trailing commas).
    4. Uses Pydantic's native, high-speed JSON validation.
    """
    cleaned_text = re.sub(r'<think>.*?(?:</think>|$)', '', raw_text, flags=re.DOTALL)

    if len(cleaned_text) > MAX_JSON_INPUT_CHARS:
        logging.error(
            "LLM response is %d chars, over the %d-char JSON parsing limit.",
            len(cleaned_text), MAX_JSON_INPUT_CHARS,
        )
        raise ValueError(
            f"Response too large to parse as JSON ({len(cleaned_text)} chars, "
            f"limit {MAX_JSON_INPUT_CHARS})."
        )

    fenced = _find_fenced_json(cleaned_text)

    if fenced is not None:
        json_str = _TRAILING_COMMA_RE.sub(r'\1', fenced)
    else:
        json_str = _scan_for_json(cleaned_text)

    try:
        if issubclass(target_class, BaseModel):
            return target_class.model_validate_json(json_str)
        data = json.loads(json_str)
        return target_class(**data)

    except ValidationError as e:
        logging.error(f"Pydantic schema validation failed for {target_class.__name__}:\n{e}")
        raise ValueError(f"Schema validation failed: {e.errors()}")
    except json.JSONDecodeError as e:
        logging.error(f"JSON decoding failed: {e}\nExtracted string: {json_str}")
        raise ValueError(f"Malformed JSON: {e}")
    except Exception as e:
        logging.error(f"Validation against {target_class.__name__} failed: {e}")
        raise ValueError(f"Schema validation failed: {e}")

