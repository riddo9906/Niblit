import os, sys
sys.path.insert(0, r'D:\NiblitAIOS\repositories\Niblit')
os.environ['NIBLIT_EXTERNAL_JWT_SECRET'] = open(r'D:\NiblitAIOS\secrets\external-jwt.secret', encoding='utf-8').read().strip()
from modules import external_identity
scopes = ['niblit.read', 'niblit.tasks.write', 'niblit.collab']
token = external_identity.issue_token('unity.agent', scopes=scopes, ttl_seconds=3600, issuer_override='http://127.0.0.1:8808')
out = sys.argv[1] if len(sys.argv) > 1 else r'D:\NiblitAIOS\tmp\unity-mcp-token.txt'
with open(out, 'w', encoding='utf-8') as handle:
    handle.write(token)
print('Wrote unity.agent token to', out)
