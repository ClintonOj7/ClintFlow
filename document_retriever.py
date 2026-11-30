"""
ClintFlow Document Retriever (Phase 5D)
=======================================
Lightweight, explainable document retrieval without vector databases or embeddings.
Features:
  - Smart chunking with overlap, preserving structural boundaries and PDF page markers.
  - Short-document optimization: avoids unnecessary chunking for compact documents.
  - Explainable keyword relevance scoring (term frequency, phrase matching, heading boosts).
  - Context budget management: configurable limits with fair multi-file budget distribution.
  - Page tracking: preserves page numbers for PDFs, safely omitted for non-PDFs.
  - Strict injection defense: formats excerpts into bounded, XML-delimited untrusted blocks.
"""

import math
import os
import re

# Configurable document context budget (in characters)
DEFAULT_DOC_CONTEXT_BUDGET = int(os.environ.get("DOCUMENT_CONTEXT_BUDGET", "8000"))

# Short documents under this length are retained as a single chunk
SHORT_DOC_THRESHOLD = 1500

# Chunking parameters for longer documents
TARGET_CHUNK_SIZE = 900
CHUNK_OVERLAP = 150

# Common English stopwords to ignore during keyword scoring
STOPWORDS = frozenset({
    "a", "about", "above", "after", "again", "against", "all", "am", "an", "and",
    "any", "are", "aren't", "as", "at", "be", "because", "been", "before", "being",
    "below", "between", "both", "but", "by", "can", "cannot", "could", "couldn't",
    "did", "didn't", "do", "does", "doesn't", "doing", "don't", "down", "during",
    "each", "few", "for", "from", "further", "had", "hadn't", "has", "hasn't",
    "have", "haven't", "having", "he", "he'd", "he'll", "he's", "her", "here",
    "here's", "hers", "herself", "him", "himself", "his", "how", "how's", "i",
    "i'd", "i'll", "i'm", "i've", "if", "in", "into", "is", "isn't", "it", "it's",
    "its", "itself", "let's", "me", "more", "most", "mustn't", "my", "myself",
    "no", "nor", "not", "of", "off", "on", "once", "only", "or", "other", "ought",
    "our", "ours", "ourselves", "out", "over", "own", "same", "shan't", "she",
    "she'd", "she'll", "she's", "should", "shouldn't", "so", "some", "such",
    "than", "that", "that's", "the", "their", "theirs", "them", "themselves",
    "then", "there", "there's", "these", "they", "they'd", "they'll", "they're",
    "they've", "this", "those", "through", "to", "too", "under", "until", "up",
    "very", "was", "wasn't", "we", "we'd", "we'll", "we're", "we've", "were",
    "weren't", "what", "what's", "when", "when's", "where", "where's", "which",
    "while", "who", "who's", "whom", "why", "why's", "with", "won't", "would",
    "wouldn't", "you", "you'd", "you'll", "you're", "you've", "your", "yours",
    "yourself", "yourselves", "tell", "show", "give", "please", "file", "document",
    "uploaded", "attachment"
})

# Summary / overview intent trigger words (explicit summary requests only)
SUMMARY_WORDS = frozenset({
    "summarize", "summary", "overview", "synopsis", "outline", "gist"
})

# Structural XML-style tags used in the prompt/envelope hierarchy (SEC-5D-01)
_STRUCTURAL_TAG_PATTERN = re.compile(
    r"[<＜]\s*([/\\]?)\s*(document_context|document|web_search_context|source|system)\b([^>＞]*)[>＞]",
    re.IGNORECASE
)


def sanitize_structural_tags(text: str) -> str:
    """
    Sanitizes structural prompt and envelope tags originating from untrusted excerpts.
    Neutralizes structural tags by converting delimiters from <...> to [...].
    Handles:
      - Standard opening/closing tags (<document>, </document>, etc.)
      - Uppercase and mixed-case variations
      - Whitespace variations around tag names and slashes
      - Tags containing arbitrary attributes
      - Nested, repeated, and interleaved structural tags
      - Self-closing tag variations (<document/>)
      - Backslash variations (<\\document>)
      - Fullwidth unicode brackets (＜, ＞)
    Preserves ordinary text, math expressions, and unrelated tags (e.g. <b>, <div>).
    """
    if not text:
        return ""

    def _repl(match):
        slash = match.group(1).strip()
        tag_name = match.group(2).lower()
        raw_attrs = match.group(3).strip()

        is_self_closing = False
        if raw_attrs.endswith("/") or raw_attrs.endswith("\\"):
            is_self_closing = True
            raw_attrs = raw_attrs[:-1].strip()

        safe_attrs = (
            raw_attrs.replace("<", "[")
            .replace(">", "]")
            .replace("＜", "[")
            .replace("＞", "]")
        )

        if slash:
            return f"[/{tag_name}]"
        elif safe_attrs:
            suffix = " /" if is_self_closing else ""
            return f"[{tag_name} {safe_attrs}{suffix}]"
        else:
            suffix = " /" if is_self_closing else ""
            return f"[{tag_name}{suffix}]"

    # Multi-pass loop to handle recursive/nested tags (e.g. <<document>>)
    curr = text
    for _ in range(5):
        next_text = _STRUCTURAL_TAG_PATTERN.sub(_repl, curr)
        if next_text == curr:
            break
        curr = next_text
    return curr


def _tokenize(text: str) -> list[str]:
    """Extracts lowercase alphanumeric words of length >= 2."""
    if not text:
        return []
    words = re.findall(r"\b[a-zA-Z0-9_\-]{2,}\b", text.lower())
    return words


def _parse_pages_from_text(extracted_text: str, file_type: str) -> list[tuple[int | None, str]]:
    """
    Parses document text into sections with page metadata.
    For PDFs, recognizes '--- Page X ---' pagination markers generated by Stage 5C.
    For non-PDF formats (TXT, MD, CSV, JSON), returns (None, full_or_section_text).
    """
    if file_type != "pdf" or "--- Page " not in extracted_text:
        return [(None, extracted_text)]

    sections = []
    page_splits = re.split(r"(?m)^---\s*Page\s+(\d+)\s*---\s*$", extracted_text)

    # If first segment is before any page marker, treat as page 1 or None
    leading_text = page_splits[0].strip()
    if leading_text:
        sections.append((1, leading_text))

    # Pattern splits: [leading, page_num_1, text_1, page_num_2, text_2, ...]
    for i in range(1, len(page_splits), 2):
        try:
            page_num = int(page_splits[i])
        except (ValueError, TypeError):
            page_num = 1
        page_content = page_splits[i + 1].strip() if i + 1 < len(page_splits) else ""
        if page_content:
            sections.append((page_num, page_content))

    return sections if sections else [(None, extracted_text)]


def _split_into_chunks(text: str, page_number: int | None, file_info: dict) -> list[dict]:
    """
    Splits text into bounded chunks with overlap.
    Preserves natural boundaries (paragraphs, lines, sentences) where possible.
    """
    cleaned_text = text.strip()
    if not cleaned_text:
        return []

    if len(cleaned_text) <= SHORT_DOC_THRESHOLD:
        return [{
            "file_id": file_info["id"],
            "filename": file_info["original_filename"],
            "file_type": file_info["file_type"],
            "page": page_number,
            "text": cleaned_text,
            "is_short": True,
        }]

    chunks = []
    # Try splitting on double newlines (paragraphs) first
    paragraphs = re.split(r"\n\s*\n", cleaned_text)
    current_chunk = []
    current_len = 0

    for para in paragraphs:
        para = para.strip()
        if not para:
            continue

        # If a single paragraph is larger than TARGET_CHUNK_SIZE, split on sentences or lines
        if len(para) > TARGET_CHUNK_SIZE:
            lines = para.split("\n")
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                if current_len + len(line) > TARGET_CHUNK_SIZE and current_chunk:
                    chunk_str = "\n".join(current_chunk)
                    chunks.append({
                        "file_id": file_info["id"],
                        "filename": file_info["original_filename"],
                        "file_type": file_info["file_type"],
                        "page": page_number,
                        "text": chunk_str,
                        "is_short": False,
                    })
                    # Overlap: keep last piece if small enough
                    overlap_len = len(current_chunk[-1]) if current_chunk else 0
                    if overlap_len < CHUNK_OVERLAP:
                        current_chunk = [current_chunk[-1], line]
                        current_len = overlap_len + len(line)
                    else:
                        current_chunk = [line]
                        current_len = len(line)
                else:
                    current_chunk.append(line)
                    current_len += len(line)
        else:
            if current_len + len(para) > TARGET_CHUNK_SIZE and current_chunk:
                chunk_str = "\n\n".join(current_chunk)
                chunks.append({
                    "file_id": file_info["id"],
                    "filename": file_info["original_filename"],
                    "file_type": file_info["file_type"],
                    "page": page_number,
                    "text": chunk_str,
                    "is_short": False,
                })
                # Maintain overlap with previous paragraph
                if len(current_chunk[-1]) <= CHUNK_OVERLAP:
                    current_chunk = [current_chunk[-1], para]
                    current_len = len(current_chunk[0]) + len(para)
                else:
                    current_chunk = [para]
                    current_len = len(para)
            else:
                current_chunk.append(para)
                current_len += len(para)

    if current_chunk:
        chunks.append({
            "file_id": file_info["id"],
            "filename": file_info["original_filename"],
            "file_type": file_info["file_type"],
            "page": page_number,
            "text": "\n\n".join(current_chunk),
            "is_short": False,
        })

    return chunks


def _score_chunk(chunk: dict, query_tokens: list[str], raw_query_lower: str, is_summary_query: bool, chunk_idx: int) -> float:
    """
    Computes an explainable keyword relevance score for a chunk.
    Factors:
      - Term frequency of meaningful query keywords in the chunk.
      - Exact multi-word phrase matching boost.
      - Heading / page marker proximity boost.
      - For summary queries, opening chunks receive an introductory boost.
    """
    text_lower = chunk["text"].lower()
    score = 0.0

    if not query_tokens:
        # If no meaningful keywords, provide minimal score only for summary queries
        return 1.0 if (is_summary_query and chunk_idx < 2) else 0.0

    matched_terms = 0
    for term in query_tokens:
        count = text_lower.count(term)
        if count > 0:
            matched_terms += 1
            # Diminishing returns for repeated words (BM25-style saturation)
            score += 1.0 + math.log(1 + count)

    # Exact multi-word phrase match boost (e.g. "quarterly revenue" or "system architecture")
    if len(query_tokens) >= 2 and len(raw_query_lower) >= 6:
        # Check if 2 or 3 consecutive terms appear as an exact phrase
        for i in range(len(query_tokens) - 1):
            phrase = f"{query_tokens[i]} {query_tokens[i+1]}"
            if phrase in text_lower:
                score += 3.0

    # Boost if match occurs near start of chunk (headers/titles)
    first_line = text_lower.split("\n", 1)[0]
    for term in query_tokens:
        if term in first_line:
            score += 1.5

    # Summary query boost: prioritize early chunks (introduction/overview)
    if is_summary_query and chunk_idx < 3:
        score += max(0.0, 3.0 - (chunk_idx * 1.0))

    # Filename keyword overlap boost
    filename_lower = chunk["filename"].lower()
    for term in query_tokens:
        if term in filename_lower:
            score += 0.5

    # If not a single query term matched and no summary boost, score is strictly 0.0
    if matched_terms == 0 and not (is_summary_query and chunk_idx < 2):
        return 0.0

    return score


def retrieve_document_context(
    files: list[dict],
    user_query: str,
    context_budget: int = DEFAULT_DOC_CONTEXT_BUDGET
) -> tuple[str | None, list[dict]]:
    """
    Retrieves and ranks relevant document chunks across one or more files.

    Args:
        files: List of file record dicts from the database (must include 'id', 'original_filename',
               'file_type', 'extracted_text').
        user_query: The user's question / message.
        context_budget: Maximum total characters of document text to inject into Groq prompt.

    Returns:
        tuple (document_context_block: str | None, document_sources: list[dict])
        - document_context_block: XML-formatted string ready for Groq prompt, or None if no relevant chunks.
        - document_sources: List of source attribution dicts for the assistant response.
    """
    if not files or not user_query:
        return None, []

    # 1. Process query keywords and intent
    query_tokens_all = _tokenize(user_query)
    query_keywords = [w for w in query_tokens_all if w not in STOPWORDS]
    raw_query_lower = user_query.strip().lower()
    is_summary_query = any(w in raw_query_lower for w in SUMMARY_WORDS)

    # 2. Extract and chunk all files
    all_chunks = []
    for f in files:
        extracted = f.get("extracted_text") or ""
        if not extracted.strip():
            continue

        page_sections = _parse_pages_from_text(extracted, f.get("file_type", ""))
        for page_num, section_text in page_sections:
            chunks = _split_into_chunks(section_text, page_num, f)
            all_chunks.extend(chunks)

    if not all_chunks:
        return None, []

    # 3. Score all chunks
    scored_chunks = []
    # Track chunk index per file to support summary position boosts
    file_chunk_indices: dict[int, int] = {}

    for chunk in all_chunks:
        fid = chunk["file_id"]
        c_idx = file_chunk_indices.get(fid, 0)
        file_chunk_indices[fid] = c_idx + 1

        score = _score_chunk(chunk, query_keywords, raw_query_lower, is_summary_query, c_idx)
        if score > 0.0:
            scored_chunks.append((score, chunk))

    # Sort chunks in descending order of relevance score
    scored_chunks.sort(key=lambda x: x[0], reverse=True)

    if not scored_chunks:
        # Avoid injecting random chunks when none matched the user's inquiry
        return None, []

    # 4. Context Budget Management & Fair Multi-File Distribution
    num_files = len(files)
    # Prevent a single large file from consuming the entire context budget
    per_file_budget = context_budget if num_files <= 1 else max(int(context_budget / num_files * 1.5), 1500)

    selected_chunks = []
    file_used_chars: dict[int, int] = {}
    total_used_chars = 0

    for score, chunk in scored_chunks:
        chunk_text = chunk["text"]
        chunk_len = len(chunk_text)
        fid = chunk["file_id"]

        current_file_chars = file_used_chars.get(fid, 0)
        if current_file_chars + chunk_len > per_file_budget and current_file_chars > 0:
            # Skip if this file has already reached its fair share and has at least one chunk
            continue

        if total_used_chars + chunk_len > context_budget:
            # If chunk is too large for remaining space, check if a trimmed version fits
            remaining_space = context_budget - total_used_chars
            if remaining_space >= 300:
                trimmed_text = chunk_text[:remaining_space].rsplit("\n", 1)[0]
                if len(trimmed_text) >= 200:
                    chunk = dict(chunk)
                    chunk["text"] = trimmed_text + "\n[...excerpt trimmed to fit context budget...]"
                    selected_chunks.append(chunk)
                    total_used_chars += len(chunk["text"])
            break

        selected_chunks.append(chunk)
        file_used_chars[fid] = current_file_chars + chunk_len
        total_used_chars += chunk_len

    if not selected_chunks:
        return None, []

    # 5. Build XML-Delimited Untrusted Context Block & Source Attribution Records
    doc_tags = []
    document_sources = []
    seen_sources = set()

    for idx, c in enumerate(selected_chunks, start=1):
        filename_safe = c["filename"].replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
        page_attr = f' page="{c["page"]}"' if c.get("page") is not None else ""
        file_id_attr = f' file_id="{c["file_id"]}"'

        # Sanitize internal excerpt text against accidental XML tag confusion (SEC-5D-01)
        excerpt_clean = sanitize_structural_tags(c["text"])

        doc_tags.append(
            f'<document id="{idx}"{file_id_attr} filename="{filename_safe}"{page_attr}>\n'
            f'{excerpt_clean}\n'
            f'</document>'
        )

        source_key = (c["file_id"], c.get("page"))
        if source_key not in seen_sources:
            seen_sources.add(source_key)
            preview_len = min(len(excerpt_clean), 240)
            preview = excerpt_clean[:preview_len].strip().replace("\n", " ")
            if len(excerpt_clean) > preview_len:
                preview += "..."

            document_sources.append({
                "file_id": c["file_id"],
                "filename": c["filename"],
                "file_type": c["file_type"],
                "page": c.get("page"),
                "excerpt": preview,
            })

    document_context_block = (
        "<document_context>\n"
        + "\n\n".join(doc_tags)
        + "\n</document_context>"
    )

    return document_context_block, document_sources
