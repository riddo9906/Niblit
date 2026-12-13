"""Public GitHub repository search and README text. Keyless and read-only."""
from __future__ import annotations

from .base import ProviderAdapter, ProviderError
from .transport import Transport

SEARCH = "https://api.github.com/search/repositories"
REPO = "https://api.github.com/repos/{}/readme"


class GitHubAdapter(ProviderAdapter):
    name = "github"
    licence = "Repository licence as declared by GitHub; NOASSERTION when undeclared"
    homepage = "https://github.com/"

    def acquire(self, topic, transport: Transport, *, limit=2):
        payload = self.json(transport, SEARCH, {"q": topic, "per_page": max(1, min(limit, 3))},
                            headers={"Accept": "application/vnd.github+json"})
        records = []
        for repo in (payload.get("items") or [])[:limit]:
            full_name = str(repo.get("full_name") or "").strip()
            if not full_name:
                continue
            url = str(repo.get("html_url") or f"https://github.com/{full_name}")
            readme = ""
            try:
                response = transport.get(REPO.format(full_name),
                                         headers={"Accept": "application/vnd.github.raw"})
                if response.status_code == 200:
                    readme = response.text[:6000]
                elif response.status_code not in (403, 404):
                    raise ProviderError(f"readme_http_{response.status_code}")
            except ProviderError:
                raise
            except Exception:
                readme = ""  # a missing README never fails the whole record
            licence = str((repo.get("license") or {}).get("spdx_id") or "") or "NOASSERTION"
            text = "\n".join(filter(None, [
                full_name,
                str(repo.get("description") or ""),
                f"Language: {repo.get('language')}" if repo.get("language") else "",
                f"Stars: {repo.get('stargazers_count')}",
                readme,
            ]))
            records.append(self.document(
                source_url=url, title=full_name, text=text[:8000],
                published_at=repo.get("created_at", ""),
                document_id=str(repo.get("id") or full_name),
                document_version=f"{repo.get('default_branch', '')}@{repo.get('pushed_at', '')}",
                licence=licence, entities=[full_name],
                keywords=[str(repo.get("language") or "")],
            ))
        return records
