# memory/company_kb.py
"""Company Knowledge Base & Policy Memory via ChromaDB.

Provides semantic search over corporate SOPs, spending thresholds,
vendor catalogs, and operational permissions.
"""

from pathlib import Path
import re
from typing import Any, Dict, List, Optional

try:
    import chromadb
    _CHROMA_AVAILABLE = True
except ImportError:
    chromadb = None
    _CHROMA_AVAILABLE = False

from tools.base import BaseTool, ToolResult

PROJECT_ROOT = Path(__file__).resolve().parent.parent
KB_DIR = str(PROJECT_ROOT / "corporate_memory")
DEFAULT_DOCS_DIR = str(PROJECT_ROOT / "memory" / "knowledge_base")
COLLECTION_NAME = "company_knowledge"


def get_chroma_client():
    """Return a persistent ChromaDB client pointing to the KB directory."""
    if not _CHROMA_AVAILABLE:
        raise RuntimeError("ChromaDB is not installed; using keyword fallback search.")
    Path(KB_DIR).mkdir(parents=True, exist_ok=True)
    return chromadb.PersistentClient(path=KB_DIR)


def _fallback_search(question: str, docs_dir: Path, n_results: int) -> str:
    """Keyword search used when ChromaDB is unavailable."""
    terms = [t for t in re.findall(r"[a-z0-9$]+", question.lower()) if len(t) > 2]
    if not terms:
        terms = question.lower().split()

    candidates = []
    for pattern in ("*.md", "*.json"):
        for path in docs_dir.rglob(pattern):
            try:
                text = path.read_text(encoding="utf-8")
            except Exception:
                continue
            lowered = text.lower()
            score = sum(lowered.count(term) for term in terms)
            if score:
                candidates.append((score, text))

    candidates.sort(key=lambda item: item[0], reverse=True)
    if not candidates:
        return "No relevant company policy found."
    return "\n\n---\n\n".join(text for _, text in candidates[:n_results])


def index_company_documents(docs_dir: str = DEFAULT_DOCS_DIR) -> int:
    """Index all company SOPs, markdown policies, and JSON reference catalogs into ChromaDB."""
    if not _CHROMA_AVAILABLE:
        print("ChromaDB is not installed; keyword fallback search will be used instead.")
        return 0

    client = get_chroma_client()
    collection = client.get_or_create_collection(name=COLLECTION_NAME)

    base_path = Path(docs_dir)
    if not base_path.exists():
        print(f"Knowledge base directory '{docs_dir}' does not exist.")
        return 0

    documents: List[str] = []
    ids: List[str] = []
    metadatas: List[Dict[str, Any]] = []

    # 1. Index Markdown SOPs
    for doc_path in base_path.rglob("*.md"):
        try:
            content = doc_path.read_text(encoding="utf-8")
            doc_id = f"sop_{doc_path.stem}"
            documents.append(content)
            ids.append(doc_id)
            metadatas.append({"source": str(doc_path), "type": "sop", "title": doc_path.stem})
        except Exception as e:
            print(f"Failed to read {doc_path}: {e}")

    # 2. Index JSON catalogs & permissions
    for json_path in base_path.rglob("*.json"):
        try:
            content = json_path.read_text(encoding="utf-8")
            doc_id = f"json_{json_path.stem}"
            documents.append(content)
            ids.append(doc_id)
            metadatas.append({"source": str(json_path), "type": "reference", "title": json_path.stem})
        except Exception as e:
            print(f"Failed to read {json_path}: {e}")

    if documents:
        collection.upsert(
            documents=documents,
            ids=ids,
            metadatas=metadatas,
        )

    count = len(documents)
    print(f"Successfully indexed {count} company documents into ChromaDB collection '{COLLECTION_NAME}'.")
    return count


def query_company_policy(question: str, n_results: int = 3) -> str:
    """Query company policies for relevant operational guidance."""
    if not _CHROMA_AVAILABLE:
        return _fallback_search(question, Path(DEFAULT_DOCS_DIR), n_results)

    try:
        client = get_chroma_client()
        collection = client.get_or_create_collection(name=COLLECTION_NAME)

        count = collection.count()
        if count == 0:
            index_company_documents()

        n = min(n_results, max(1, collection.count()))
        results = collection.query(query_texts=[question], n_results=n)
        docs = results.get("documents", [[]])[0]
        return "\n\n---\n\n".join(docs) if docs else "No relevant company policy found."
    except Exception as exc:
        print(f"Policy vector search failed ({exc}); using keyword fallback.")
        return _fallback_search(question, Path(DEFAULT_DOCS_DIR), n_results)


class PolicyQueryTool(BaseTool):
    """Tool allowing AI Operator to look up company SOPs, limits, and rules."""

    name = "query_company_policy"
    description = (
        "Look up company SOPs, spending approval thresholds, vendor policies, "
        "and operational permissions before executing actions."
    )

    def execute(self, question: str, **kwargs) -> ToolResult:
        try:
            context = query_company_policy(question)
            return ToolResult(
                tool_name=self.name,
                success=True,
                output=context,
            )
        except Exception as e:
            return ToolResult(
                tool_name=self.name,
                success=False,
                output="",
                error=f"Policy query failed: {str(e)}",
            )

    def schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "question": {
                            "type": "string",
                            "description": "Question about company policy, approval thresholds, or vendor rules (e.g. 'What is the approval threshold for invoices?')",
                        }
                    },
                    "required": ["question"],
                },
            },
        }
