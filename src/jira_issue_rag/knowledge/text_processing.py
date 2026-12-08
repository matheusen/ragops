"""text_processing.py
Funções puras usadas pelo pipeline da base de conhecimento (livros/artigos).

Sem I/O: tokenização, stopwords PT/EN, extração de tópicos, detecção de
títulos de seção e legendas, limpeza de páginas (cabeçalho/rodapé repetidos,
hifenização) e avaliação da camada de texto de PDFs. Fica separado do
ArticleStore para poder ser testado sem Qdrant/Neo4j.
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter

# ── Normalização ─────────────────────────────────────────────────────────────

_MULTISPACE = re.compile(r"\s+")
_PAGE_BREAK = re.compile(r"\[\[PAGE_BREAK:(\d+)]]")


def fold(text: str) -> str:
    """Minúsculas e sem acentos ("Replicação" -> "replicacao")."""
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch)).lower()


def normalize_spaces(text: str) -> str:
    return _MULTISPACE.sub(" ", text).strip()


# ── Stopwords ────────────────────────────────────────────────────────────────
# Palavras funcionais: removidas de queries, do vetor esparso e dos tópicos.
_FUNCTION_WORDS = """
a o e de da do das dos em no na nos nas um uma uns umas para pra por pelo pela pelos pelas com sem sob sobre
entre ao aos as os que se nao mas ou como mais menos muito muita muitos muitas pouco pouca ja tambem ainda so
este esta estes estas esse essa esses essas isto isso aquilo aquele aquela aqueles aquelas deste desta destes
destas desse dessa desses dessas neste nesta nestes nestas nesse nessa nesses nessas daquele daquela naquele
naquela ele ela eles elas eu tu nos vos voce voces lhe lhes me te nosso nossa nossos nossas seu sua seus suas
dele dela deles delas ser sao era eram foi foram sera serao sendo sido seja sejam estar estao estava estavam
esteve ter tem tinha tinham teve tido haver ha havia fazer faz fazem fez feito feita pode podem poder podia
deve devem dever quando onde qual quais quem cujo cuja porque pois porem contudo entretanto todavia embora
caso entao assim logo todo toda todos todas algum alguma alguns algumas nenhum nenhuma outro outra outros
outras mesmo mesma mesmos mesmas cada qualquer quaisquer tao tanto tanta tantos tantas quanto quanta quantos
quantas bem aqui ali la agora sempre nunca depois antes durante desde ate apos atraves conforme sim
the an and or but if then else of to in on at by for with from as into onto over under about above below
between through during before after is are was were be been being am do does did done doing have has had
having will would shall should can could may might must this that these those it its they them their theirs
we us our ours you your yours he him his she her hers me my mine not no nor only own same so than too very
just also even still yet already however therefore thus hence although though because since while whereas
what which who whom whose when where why how all any both each few more most other some such many much
several here there now once again further less least upon via per across around among toward towards within
without i s t d ll ve re don doesn isn aren won let lets
"""
STOPWORDS: frozenset[str] = frozenset(fold(word) for word in _FUNCTION_WORDS.split())

# Palavras genéricas de livro/documento: não servem como "tópico" do mindmap,
# mas continuam pesquisáveis (ex.: "hash table" precisa de "table").
_TOPIC_NOISE_WORDS = """
chapter chapters capitulo capitulos section sections secao secoes page pages pagina paginas figure figures
figura figuras table tables tabela tabelas fig appendix apendice anexo example examples exemplo exemplos
note notes nota notas see shown show shows showing following follows follow next previous like make makes
made making get gets got getting use uses used using usar usa usam usado usada usados usadas utilizar
utilizado utilizada one two three four five six seven eight nine ten first second third last new old way ways
case cases thing things part parts number numbers lot lots kind kinds type types well good better best great
need needs needed want wants different possible important example simply simple really actually often usually
always never something anything everything someone everyone people time times year years day days work works
working worked look looks looking take takes taken give gives given put puts call called calls set sets
able around based basically every either neither whether rather quite almost another others
primeiro primeira segundo segunda terceiro novo nova novos novas maior menor melhor pior forma formas tipo
tipos coisa coisas parte partes vez vezes exemplo precisa precisam partir sempre muito grande grandes pequeno
global context local title caption contexto
author authors manuscript pubmed pmid doi et al ibid available accessed copyright rights reserved downloaded
including include includes increased increase decreased associated among within across individuals participants
"""
TOPIC_NOISE: frozenset[str] = frozenset(fold(word) for word in _TOPIC_NOISE_WORDS.split())

# ── Tokenização ──────────────────────────────────────────────────────────────

_SPARSE_TOKEN = re.compile(r"[a-z0-9_./:-]+")
_WORD = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]+")
_PHRASE_BREAK = re.compile(r"[.,;:!?()\[\]{}\"“”|/\n]+")
_EDGE_PUNCT = ".:/-_"


def sparse_tokens(text: str) -> list[str]:
    """Tokens para o vetor esparso (BM25-like) e para termos de query.

    Mantém identificadores técnicos (``read_committed``, ``v1.2``, ``api/v1``),
    remove pontuação nas bordas e palavras funcionais.
    """
    tokens: list[str] = []
    for raw in _SPARSE_TOKEN.findall(fold(text)):
        token = raw.strip(_EDGE_PUNCT)
        if len(token) < 2 or token in STOPWORDS:
            continue
        tokens.append(token)
    return tokens


def query_terms(query: str, limit: int | None = None) -> list[str]:
    terms = list(dict.fromkeys(token for token in sparse_tokens(query) if len(token) >= 3))
    return terms[:limit] if limit else terms


def word_tokens(text: str) -> set[str]:
    return {fold(word) for word in _WORD.findall(text)} | set(sparse_tokens(text))


def _term_matches(term: str, tokens: set[str]) -> bool:
    if term in tokens:
        return True
    # "Stemming" barato: replicas ~ replica, replicacao ~ replicar
    if len(term) >= 5:
        stem = term[: max(5, len(term) - 3)]
        return any(token.startswith(stem) for token in tokens if len(token) >= 5)
    return False


def term_coverage(terms: list[str], text: str) -> float:
    if not terms:
        return 0.0
    tokens = word_tokens(text)
    matched = sum(1 for term in terms if _term_matches(term, tokens))
    return round(matched / len(terms), 4)


# ── Tópicos ──────────────────────────────────────────────────────────────────


def is_meaningful_topic(term: str) -> bool:
    key = fold(term).strip()
    if len(key) < 4:
        return False
    parts = key.split()
    if not parts or any(part in STOPWORDS or part in TOPIC_NOISE for part in parts):
        return False
    if any(not part.isalpha() for part in parts):
        return False
    return True


def extract_topics(text: str, top_n: int = 8) -> list[str]:
    """Palavras-chave de um trecho: unigramas e bigramas frequentes, sem stopwords.

    Bigramas ("leader election", "consistent hashing") precisam aparecer 2+ vezes.
    """
    # Pontuação quebra a sequência: não forma bigrama atravessando frases/vírgulas.
    words: list[str | None] = []
    for segment in _PHRASE_BREAK.split(text):
        words.extend(_WORD.findall(segment))
        words.append(None)
    unigram_counts: Counter[str] = Counter()
    bigram_counts: Counter[str] = Counter()
    display: dict[str, Counter[str]] = {}
    first_seen: dict[str, int] = {}
    previous: tuple[str, str] | None = None

    for position, word in enumerate(words):
        if word is None:
            previous = None
            continue
        key = fold(word)
        lowered = word.lower()
        usable = len(key) >= 3 and key not in STOPWORDS and key not in TOPIC_NOISE
        if not usable:
            previous = None
            continue
        if len(key) >= 4:
            unigram_counts[key] += 1
            display.setdefault(key, Counter())[lowered] += 1
            first_seen.setdefault(key, position)
        if previous is not None:
            bigram_key = f"{previous[0]} {key}"
            bigram_counts[bigram_key] += 1
            display.setdefault(bigram_key, Counter())[f"{previous[1]} {lowered}"] += 1
            first_seen.setdefault(bigram_key, position)
        previous = (key, lowered)

    scored: dict[str, float] = {key: float(count) for key, count in unigram_counts.items()}
    for key, count in bigram_counts.items():
        if count >= 2:
            scored[key] = count * 2.0
    ranked = sorted(scored, key=lambda key: (-scored[key], first_seen.get(key, 0)))
    return [display[key].most_common(1)[0][0] for key in ranked[:top_n]]


def document_topics(topics_per_chunk: list[list[str]], top_n: int = 25) -> list[str]:
    """Tópicos do documento: os que aparecem em mais trechos (não a união de tudo)."""
    counts: Counter[str] = Counter()
    display: dict[str, str] = {}
    for topics in topics_per_chunk:
        for topic in dict.fromkeys(topics):
            if not is_meaningful_topic(topic):
                continue
            key = fold(topic)
            counts[key] += 1
            display.setdefault(key, topic)
    min_count = 2 if len(topics_per_chunk) >= 10 else 1
    ranked = [key for key, count in counts.most_common() if count >= min_count]
    return [display[key] for key in ranked[:top_n]]


# ── Páginas ──────────────────────────────────────────────────────────────────


def split_pages_all(text: str) -> list[tuple[int | None, str]]:
    """Divide pelos marcadores [[PAGE_BREAK:n]] mantendo páginas vazias."""
    if not _PAGE_BREAK.search(text):
        return [(None, text)]
    parts = _PAGE_BREAK.split(text)
    pages: list[tuple[int | None, str]] = []
    prefix = parts[0].strip()
    if prefix:
        pages.append((None, prefix))
    for idx in range(1, len(parts), 2):
        page_text = parts[idx + 1] if idx + 1 < len(parts) else ""
        pages.append((int(parts[idx]), page_text.strip()))
    return pages


def text_layer_quality(text: str) -> dict[str, float | int | bool]:
    """Diz se a camada de texto de um PDF é utilizável (ou se é um PDF escaneado).

    O pypdf sempre devolve os marcadores de página, mesmo sem texto nenhum;
    por isso "texto não vazio" não serve como critério.
    """
    pages = split_pages_all(text)
    alnum_counts = [sum(ch.isalnum() for ch in page_text) for _, page_text in pages]
    total_pages = max(1, len(pages))
    pages_with_text = sum(1 for count in alnum_counts if count >= 40)
    total_alnum = sum(alnum_counts)
    ratio = pages_with_text / total_pages
    return {
        "pages": len(pages),
        "pages_with_text": pages_with_text,
        "text_page_ratio": round(ratio, 4),
        "total_alnum_chars": total_alnum,
        "usable": total_alnum >= 200 and ratio >= 0.5,
    }


_PAGE_NUMBER_LINE = re.compile(r"^\s*(?:page|p[aá]gina|p[aá]g\.?|p\.)?\s*[\divxlc]{1,6}\s*(?:of|de)?\s*\d{0,4}\s*$", re.IGNORECASE)
_HYPHEN_BREAK = re.compile(r"([A-Za-zÀ-ÖØ-öø-ÿ])-\n\s*([a-zà-öø-ÿ])")


def _line_signature(line: str) -> str:
    signature = fold(line)
    signature = re.sub(r"\d+", "#", signature)
    return _MULTISPACE.sub(" ", signature).strip()


def _running_line_candidate(line: str) -> bool:
    """Cabeçalho/rodapé corrido é curto e não termina frase ("12 | Chapter 3: Replication").
    Linhas de corpo que se repetem (frases iguais) não entram."""
    stripped = line.strip()
    return 0 < len(stripped) <= 70 and not stripped.endswith((".", "!", "?", ";", ","))


def clean_pages(
    pages: list[tuple[int | None, str]],
    *,
    edge_lines: int = 3,
) -> list[tuple[int | None, str]]:
    """Remove cabeçalhos/rodapés repetidos, números de página e hifenização de quebra de linha.

    Dois critérios para linha corrida (comparada sem dígitos, então "Page 12" = "Page 13"):
      1. curta e sem fim de frase, nas `edge_lines` linhas das bordas, em ≥ 2% das páginas
         ("12 | Chapter 3: Replication");
      2. em documentos com 10+ páginas, qualquer linha nas 2 posições mais externas que se
         repete em ≥ 40% delas — rodapés longos ou com ponto, como
         "Circulation. Author manuscript; available in PMC 2017." e marcas d'água laterais.
         Frases de corpo não se repetem na borda de quase metade das páginas; em documentos
         curtos não há estatística para distinguir, então só vale o critério 1.
    """
    normalized_pages = [
        (page_number, _HYPHEN_BREAK.sub(r"\1\2", unicodedata.normalize("NFKC", page_text)))
        for page_number, page_text in pages
    ]

    running: set[str] = set()
    total = len(normalized_pages)
    if total >= 4:
        short: Counter[str] = Counter()
        outer: Counter[str] = Counter()
        for _, page_text in normalized_pages:
            lines = [line for line in page_text.splitlines() if line.strip()]
            edge = lines[:edge_lines] + lines[-edge_lines:]
            short.update({_line_signature(line) for line in edge if _running_line_candidate(line)})
            outermost = lines[:2] + lines[-2:]
            outer.update({_line_signature(line) for line in outermost if len(line.strip()) <= 200})
        short_threshold = max(3, math.ceil(total * 0.02))
        outer_threshold = max(5, math.ceil(total * 0.4))
        running = {signature for signature, count in short.items() if count >= short_threshold and signature}
        if total >= 10:
            running |= {signature for signature, count in outer.items() if count >= outer_threshold and signature}

    cleaned: list[tuple[int | None, str]] = []
    for page_number, page_text in normalized_pages:
        lines = page_text.splitlines()
        non_empty = [index for index, line in enumerate(lines) if line.strip()]
        edge_indexes = set(non_empty[:edge_lines] + non_empty[-edge_lines:])
        kept: list[str] = []
        for index, line in enumerate(lines):
            stripped = line.strip()
            if stripped and _PAGE_NUMBER_LINE.match(stripped):
                continue
            if index in edge_indexes and _line_signature(stripped) in running:
                continue
            kept.append(line.rstrip())
        cleaned.append((page_number, "\n".join(kept).strip()))
    return cleaned


# ── Títulos, legendas e tabelas ──────────────────────────────────────────────

_MD_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*$")
_STRUCT_HEADING = re.compile(
    r"^(?:chapter|cap[ií]tulo|part|parte|section|se[cç][aã]o|appendix|ap[eê]ndice|anexo|unit|unidade|lesson|li[cç][aã]o)\b",
    re.IGNORECASE,
)
_NUMBERED_HEADING = re.compile(r"^(\d{1,2}(?:\.\d{1,2}){0,3})\.?\s+(\S.*)$")
_TOC_LEADER = re.compile(r"(?:\.\s?){4,}|\s{3,}\d{1,4}$")
_BULLET = re.compile(r"^[•·▪●○◦\-*–—>]\s*")
_SENTENCE_END = (".", "!", "?", ":", ";", '"', "”", ")", "]")
_CAPTION = re.compile(
    r"^\s*(?P<kind>table|tabela|quadro|figure|figura|fig\.?|gr[aá]fico|chart|diagram|diagrama|imagem|image)"
    r"\s*(?P<num>\d+(?:[.\-–:]\d+)*|[ivxlc]+)\b"
    # depois do número: pontuação, fim de linha ou palavra capitalizada ("Table 1 shows" não é legenda)
    r"(?=\s*[.:\-–—|]|\s+(?-i:[A-ZÀ-Ý(\"“])|\s*$)",
    re.IGNORECASE,
)
_NUMERIC_TOKEN = re.compile(r"(?<![A-Za-z])[-+]?\d+(?:[.,]\d+)?%?(?![A-Za-z])")


def _is_title_case(words: list[str]) -> bool:
    significant = [word for word in words if len(word) > 3 and word[0].isalpha()]
    if not significant or not words[0][:1].isupper():
        return False
    return all(word[0].isupper() for word in significant)


def line_ends_sentence(line: str) -> bool:
    return line.rstrip().endswith(_SENTENCE_END)


def heading_text(line: str, *, prev_line_ended: bool = True) -> str | None:
    """Retorna o título se a linha parecer um título de seção, senão None.

    Regras estritas: linhas de corpo quebradas no meio de uma frase
    (``prev_line_ended=False``) nunca viram título, exceto headings markdown.
    """
    stripped = line.strip()
    if not stripped:
        return None
    markdown = _MD_HEADING.match(stripped)
    if markdown:
        return markdown.group(1).strip()[:180]
    if not prev_line_ended:
        return None
    if len(stripped) < 3 or len(stripped) > 100 or _BULLET.match(stripped):
        return None
    if stripped.endswith((".", ",", ";", "!", "?", ":")) or _TOC_LEADER.search(stripped):
        return None
    words = stripped.split()
    letters = [ch for ch in stripped if ch.isalpha()]
    if len(words) > 12 or len(letters) < 3:
        return None
    if _CAPTION.match(stripped):
        return None
    if _CITATION_HINT.search(stripped) or ";" in stripped:  # citação ou lista ("A (AB); C (CD)"), não título
        return None
    if _STRUCT_HEADING.match(stripped):
        return stripped[:180]
    numbered = _NUMBERED_HEADING.match(stripped)
    if numbered:
        number, rest = numbered.groups()
        rest_words = rest.split()
        if not rest[:1].isalpha() or not rest[:1].isupper():
            return None
        if "." in number and len(rest_words) <= 10:
            return stripped[:180]
        if "." not in number and len(rest_words) <= 8 and _is_title_case(rest_words):
            return stripped[:180]
        return None
    if stripped == stripped.upper() and len(letters) >= 4 and len(words) <= 10:
        return stripped[:180]
    if len(words) <= 8 and _is_title_case(words):
        return stripped[:180]
    return None


def caption_kind(line: str) -> str | None:
    """'table' / 'figure' quando a linha começa com "Tabela 3", "Figure 5-1" etc."""
    match = _CAPTION.match(line)
    if not match:
        return None
    kind = fold(match.group("kind"))
    return "table" if kind in {"table", "tabela", "quadro"} else "figure"


def is_markdown_table_line(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith("|") and stripped.count("|") >= 2


def is_numeric_row(line: str) -> bool:
    stripped = line.strip()
    if not stripped or len(stripped) > 160:
        return False
    numbers = _NUMERIC_TOKEN.findall(stripped)
    return len(numbers) >= 3 or (len(numbers) >= 2 and len(re.findall(r"\s{2,}|\t", stripped)) >= 2)


def classify_block(text: str) -> str:
    """'table' | 'figure' | 'text' — por estrutura, nunca por substring de palavra."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return "text"
    kind = caption_kind(lines[0])
    if kind:
        return kind
    if sum(1 for line in lines if is_markdown_table_line(line)) >= 2:
        return "table"
    if len(lines) >= 3:
        numeric = sum(1 for line in lines if is_numeric_row(line))
        if numeric / len(lines) >= 0.6:
            return "table"
    return "text"


# ── Bibliografia ─────────────────────────────────────────────────────────────

_CITATION_HINT = re.compile(
    r"\bdoi\s*[:.]|\bdoi\.org|\bpmid\b|\[pubmed|\bpubmed\b|\bet al\.|\bibid\b|\bvol\.\s*\d|\bpp?\.\s*\d+\s*[-–]\s*\d+"
    r"|\b(?:19|20)\d{2}\s*[;:]\s*\d+|\b\d+\s*\(\d+\)\s*:\s*\d+|https?://\S+|\bisbn\b|\barxiv\b",
    re.IGNORECASE,
)
# "Arterburn DE, Olsen MK, Smith VA," ou "Smith, J., Doe, A.," — três autores seguidos
_AUTHOR_RUN = re.compile(
    r"(?:\b[A-ZÀ-Ý][\w'’-]+,?\s+(?:[A-Z]\.?\s?){1,3}[,.;]\s*){3,}"
    r"|(?:\b[A-ZÀ-Ý][\w'’-]+,\s+(?:[A-Z]\.\s?){1,3},?\s*(?:and|&|e)?\s*){3,}"
)


def is_reference_block(text: str) -> bool:
    """Trecho de bibliografia/referências (lista de citações), não conteúdo explicativo.

    Conta sinais de citação (DOI, PubMed, "et al.", "2014;384:766", listas de autores) por
    25 palavras. Um parágrafo normal que cita um autor fica bem abaixo de 1 sinal por 25 palavras."""
    words = len(text.split())
    if words < 15:
        return False
    hints = len(_CITATION_HINT.findall(text)) + 2 * len(_AUTHOR_RUN.findall(text))
    return hints / (words / 25) >= 1.0


# ── Frases ───────────────────────────────────────────────────────────────────

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[\"“(\[]?[A-ZÀ-Ý0-9])")


def split_sentences(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_SPLIT.split(text) if part.strip()]


def hard_wrap(text: str, max_chars: int) -> list[str]:
    """Quebra por palavras um trecho sem pontuação maior que max_chars."""
    if len(text) <= max_chars:
        return [text]
    pieces: list[str] = []
    current: list[str] = []
    size = 0
    for word in text.split():
        if current and size + len(word) + 1 > max_chars:
            pieces.append(" ".join(current))
            current, size = [], 0
        current.append(word)
        size += len(word) + 1
    if current:
        pieces.append(" ".join(current))
    return pieces


def tail_for_overlap(text: str, overlap_chars: int) -> str:
    """Últimas frases inteiras de um chunk (até overlap_chars) para abrir o próximo."""
    if overlap_chars <= 0:
        return ""
    tail: list[str] = []
    size = 0
    for sentence in reversed(split_sentences(text)):
        if size + len(sentence) > overlap_chars:
            break
        tail.insert(0, sentence)
        size += len(sentence) + 1
    return " ".join(tail)
