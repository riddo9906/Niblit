"""Local document indexing and bounded, page-cited chat retrieval.

Uploaded bytes never become model input. Indexes live in process memory and
must be reattached after restart; this is not permanent knowledge promotion.
"""
from collections import Counter, OrderedDict
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from math import log
from pathlib import Path
import re
from threading import RLock
from uuid import uuid4

MAX_BYTES = 50_000_000
MAX_PAGES = 1200
MAX_TEXT = 2_000_000
MAX_CONTEXT = 18000
TEXT_TYPES = {'.txt', '.md', '.py', '.js', '.ts', '.tsx', '.jsx', '.json', '.csv', '.rst', '.html', '.css', '.xml', '.yaml', '.yml', '.log'}
STOP = set('the a an and or to of in on is are it this that for with from attached attachment file document pdf view read summarize summary please me what does how can you about'.split())
LABELS = {'page': 'Page', 'sheet': 'Sheet', 'part': 'Section'}


def words(text):
    return [word for word in re.findall(r'[a-z0-9_]{2,}', text.lower()) if word not in STOP]


class AttachmentError(ValueError):
    pass


def extractive_answer(document_context):
    """Build a cited answer from already-selected excerpts, without a model.

    The reply is the indexed passage text with document and page/sheet
    references, so a model outage cannot be mistaken for interpretation.
    """
    quote_re = re.compile(r'\[(Page|Sheet|Section) (\d+)\]\n(.*?)(?=\n\[(?:Page|Sheet|Section) |\Z)', re.S)
    quotes = []
    for block in re.split(r'(?=^DOCUMENT )', document_context['text'], flags=re.M):
        header = re.match(r'DOCUMENT (.+)', block)
        if not header:
            continue
        name = header.group(1).strip()
        for match in quote_re.finditer(block):
            snippet = ' '.join(match.group(3).split())
            if snippet:
                quotes.append((name, match.group(1), int(match.group(2)), snippet[:700]))
    if not quotes:
        raise AttachmentError('No readable excerpt was found for this question')
    quoted = quotes[:3]
    body = '\n\n'.join(f'From {name}, {label.lower()} {number}:\n"{snippet}"'
                       for name, label, number, snippet in quoted)
    reply = ('Model inference is unavailable in this build, so this is an extractive answer: the '
             'text below is quoted from the indexed document, not generated or interpreted.\n\n'
             + body)
    citations = [{'name': name, 'unit': label.lower(), 'number': number}
                 for name, label, number, _ in quoted]
    return {'reply': reply, 'source': 'extractive.evidence_only', 'model': None,
            'degraded': True, 'citations': citations,
            'document_sources': document_context['sources'],
            'validation': {'grounding': 'verbatim_quote_from_indexed_document',
                           'generation_performed': False,
                           'scope': 'selected excerpts only; full document is not in the prompt'}}


class AttachmentStore:
    def __init__(self):
        self.lock = RLock()
        self.documents = OrderedDict()

    def ingest(self, name, data):
        if not isinstance(name, str) or not name or len(name) > 200 or any(c in name for c in '/\\\r\n\x00'):
            raise AttachmentError('Use a filename without directory components')
        if not data or len(data) > MAX_BYTES:
            raise AttachmentError('Attachments must be non-empty and at most 50 MB')
        suffix = Path(name).suffix.lower()
        truncated = False
        unit = 'page'
        if suffix == '.pdf':
            if b'%PDF-' not in data[:1024]:
                raise AttachmentError('This file does not contain a PDF header')
            try:
                from pypdf import PdfReader
                reader = PdfReader(BytesIO(data), strict=False)
                if reader.is_encrypted and not reader.decrypt(''):
                    raise AttachmentError('This PDF is encrypted; provide an unlocked copy')
                page_count = len(reader.pages)
                pages, remaining = [], MAX_TEXT
                for index in range(min(page_count, MAX_PAGES)):
                    if remaining <= 0:
                        truncated = True
                        break
                    text = (reader.pages[index].extract_text() or '').strip()
                    bounded = text[:min(remaining, 16000)]
                    truncated |= len(bounded) < len(text)
                    remaining -= len(bounded)
                    if bounded:
                        pages.append((index + 1, bounded))
                truncated |= page_count > MAX_PAGES
            except AttachmentError:
                raise
            except ImportError:
                raise AttachmentError('The PDF parser is missing from this Core build') from None
            except Exception:
                raise AttachmentError('This PDF could not be parsed; it may be damaged or unsupported') from None
            if not pages:
                raise AttachmentError('No readable PDF text was found. This document needs OCR; no content was sent to a model')
        elif suffix == '.docx':
            try:
                from docx import Document
            except ImportError:
                raise AttachmentError('The DOCX parser is missing from this Core build') from None
            try:
                document = Document(BytesIO(data))
                parts = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
                for table in document.tables:
                    for row in table.rows:
                        cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                        if cells:
                            parts.append(' | '.join(cells))
            except Exception:
                raise AttachmentError('This DOCX could not be parsed; it may be damaged or unsupported') from None
            text = '\n'.join(parts)
            if not text.strip():
                raise AttachmentError('No readable text was found in this DOCX')
            pages, page_count = [(1, text[:MAX_TEXT])], 1
            truncated = len(text) > MAX_TEXT
            unit = 'part'
        elif suffix in ('.xlsx', '.xlsm'):
            try:
                from openpyxl import load_workbook
            except ImportError:
                raise AttachmentError('The XLSX parser is missing from this Core build') from None
            try:
                workbook = load_workbook(BytesIO(data), read_only=True, data_only=True)
            except Exception:
                raise AttachmentError('This spreadsheet could not be parsed; it may be damaged or unsupported') from None
            pages, remaining = [], MAX_TEXT
            try:
                for index, sheet in enumerate(workbook.worksheets, 1):
                    rows = []
                    for row in sheet.iter_rows(values_only=True):
                        cells = [str(value) for value in row if value not in (None, '')]
                        if cells:
                            rows.append(' | '.join(cells))
                        if sum(len(item) for item in rows) > 60000:
                            truncated = True
                            break
                    if rows:
                        content = '\n'.join(rows)[:remaining]
                        pages.append((index, content))
                        remaining -= len(content)
                    if remaining <= 0:
                        truncated = True
                        break
                sheet_count = len(workbook.sheetnames)
            finally:
                workbook.close()
            if not pages:
                raise AttachmentError('No readable cell values were found in this spreadsheet')
            page_count, unit = sheet_count, 'sheet'
        elif suffix in TEXT_TYPES:
            if len(data) > 2_000_000:
                raise AttachmentError('Text attachments are limited to 2 MB')
            try:
                text = data.decode('utf-8-sig')
            except UnicodeDecodeError:
                raise AttachmentError('This attachment is not readable UTF-8 text') from None
            if '\x00' in text or not text.strip():
                raise AttachmentError('This attachment does not contain readable text')
            pages, page_count = [(1, text[:MAX_TEXT])], 1
            truncated = len(text) > MAX_TEXT
            unit = 'page'
        else:
            raise AttachmentError('Supported attachments: PDF, DOCX, XLSX, text, Markdown, source code, CSV and JSON')

        chunks = []
        for page, text in pages:
            for offset in range(0, len(text), 1500):
                content = text[offset:offset + 1800]
                chunks.append({'page': page, 'text': content, 'terms': Counter(words(content))})
        frequencies = Counter(term for chunk in chunks for term in chunk['terms'])
        metadata = {'id': uuid4().hex, 'name': name,
            'kind': 'pdf' if suffix == '.pdf' else 'docx' if suffix == '.docx' else 'xlsx' if suffix in ('.xlsx', '.xlsm') else 'text',
            'unit': unit,
            'sha256': sha256(data).hexdigest(), 'bytes': len(data), 'page_count': page_count,
            'pages_indexed': len(pages), 'characters_indexed': sum(len(text) for _, text in pages),
            'chunks_indexed': len(chunks), 'truncated': truncated,
            'indexed_at': datetime.now(timezone.utc).isoformat(), 'retention': 'Until Core restarts or the index is evicted'}
        with self.lock:
            while len(self.documents) >= 8:
                self.documents.popitem(last=False)
            self.documents[metadata['id']] = (metadata, chunks, frequencies)
        self._event('document.attachment.indexed', metadata)
        return metadata

    def context(self, ids, query):
        if not isinstance(ids, list) or len(ids) > 4 or any(not isinstance(item, str) for item in ids):
            raise AttachmentError('At most four attachment IDs are supported')
        with self.lock:
            try:
                documents = [self.documents[item] for item in dict.fromkeys(ids)]
            except KeyError:
                raise AttachmentError('This attachment index expired. Reattach the document before asking about it') from None
        contexts, sources = [], []
        budget = MAX_CONTEXT // max(len(documents), 1)
        query_terms = set(words(query))
        for metadata, chunks, frequencies in documents:
            def score(chunk):
                return sum((chunk['terms'][term] / (chunk['terms'][term] + .8)) *
                    log(1 + len(chunks) / (1 + frequencies[term])) for term in query_terms if chunk['terms'][term])
            ranked = sorted(enumerate(chunks), key=lambda item: (-score(item[1]), item[0]))
            chosen, page_counts, remaining = [], Counter(), budget
            for _, chunk in ranked:
                if remaining < 300 or len(chosen) >= 6:
                    break
                if page_counts[chunk['page']] >= 2:
                    continue
                content = chunk['text'][:remaining]
                remaining -= len(content)
                page_counts[chunk['page']] += 1
                chosen.append(f"[{LABELS.get(metadata.get('unit'), 'Page')} {chunk['page']}]\n{content}")
            contexts.append(f"DOCUMENT {metadata['name']}\nIndexed {metadata['pages_indexed']} of {metadata['page_count']} pages. "
                f"Relevant excerpts only; full document is not in the prompt. Index truncated: {metadata['truncated']}.\n" + '\n\n'.join(chosen))
            sources.append({**metadata, 'pages_selected': list(page_counts), 'characters_selected': budget - remaining})
        result = {'text': '\n\n'.join(contexts), 'sources': sources}
        if sources:
            self._event('document.attachment.context.selected', {'sources': [
                {key: source[key] for key in ('id', 'name', 'pages_selected', 'characters_selected')} for source in sources]})
        return result

    def answer(self, ids, query):
        """Quote the selected excerpts when no model can answer."""
        return extractive_answer(self.context(ids, query))

    @staticmethod
    def _event(kind, payload):
        from modules.event_bus import get_event_bus, NiblitEvent
        get_event_bus().publish(NiblitEvent(type=kind, source='chat_attachment_index', payload=payload))


attachment_store = AttachmentStore()
