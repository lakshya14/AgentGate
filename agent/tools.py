import httpx
from typing import Dict, Any, List, Optional

async def _github_request(
    method: str, 
    repo: str, 
    endpoint: str, 
    token: str, 
    json_data: Optional[Dict[str, Any]] = None
) -> Any:
    """Helper to execute GitHub API requests and handle headers & clients."""
    url = f"https://api.github.com/repos/{repo}/{endpoint}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"
    }
    
    # Context manager properly closes the client after request
    async with httpx.AsyncClient() as client:
        response = await client.request(method, url, headers=headers, json=json_data)
        response.raise_for_status()
        return response.json()

async def get_issue_details(repo: str, issue_number: int, token: str) -> Dict[str, Any]:
    """Fetch the details of a GitHub issue."""
    return await _github_request("GET", repo, f"issues/{issue_number}", token)

async def get_repo_labels(repo: str, token: str) -> List[Dict[str, Any]]:
    """Fetch all available labels for the repository."""
    return await _github_request("GET", repo, "labels", token)

async def post_comment(repo: str, issue_number: int, body: str, token: str) -> Dict[str, Any]:
    """Post a comment on a GitHub issue."""
    return await _github_request("POST", repo, f"issues/{issue_number}/comments", token, json_data={"body": body})

async def add_labels(repo: str, issue_number: int, labels: List[str], token: str) -> List[Dict[str, Any]]:
    """Add labels to a GitHub issue."""
    return await _github_request("POST", repo, f"issues/{issue_number}/labels", token, json_data={"labels": labels})

async def close_issue(repo: str, issue_number: int, token: str) -> Dict[str, Any]:
    """Close a GitHub issue (update its state to 'closed')."""
    return await _github_request("PATCH", repo, f"issues/{issue_number}", token, json_data={"state": "closed"})
