#!/usr/bin/env python3
"""
NIBLIT ROUTER MODULE — FULLY ENHANCED WITH SELF-AWARENESS

Enhanced version with self-aware responses about improvements and introspection.
Retains all original command handling and logic 100%.
"""

import logging
import threading as _threading
import json
import ast as _ast
import re
import time
from datetime import datetime
from typing import Optional
from modules.slsa_manager import slsa_manager

log = logging.getLogger("NiblitRouter")

# Maximum character length for a single gap-learned KB fact value
_GAP_FACT_MAX_LEN = 500

# Regex matching ISO 8601 timestamp strings stored as KB values
# (e.g. "2026-04-11T19:04:51.210807") — these are not human-readable facts.
_ISO_TIMESTAMP_RE = re.compile(r'^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}')

# ─────────────────────────────────
try:
    from modules.utils import timestamp, safe_call
except Exception:
    def timestamp():
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def safe_call(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except Exception:
            name = getattr(fn, "__name__", repr(fn))
            log.debug("safe_call suppressed exception for %s", name, exc_info=True)
            return f"[ERROR::{name}]"

# ─────────────────────────────────
class ChatDetector:
    """Detects message type: self-referential, self-introspection, info query, chat, or system"""

    # Self-improvement/introspection patterns - asking about Niblit's potential improvements
    SELF_INTROSPECTION_PATTERNS = [
        r'what\s+would\s+you\s+improve',
        r'how\s+could\s+you\s+improve',
        r'what\s+would\s+you\s+change',
        r'what\s+do\s+you\s+struggle\s+with',
        r'what\s+are\s+your\s+limitations',
        r'what\s+can\s+you\s+not\s+do',
        r'what\s+would\s+make\s+you\s+better',
        r'how\s+can\s+you\s+be\s+better',
        r'what\s+are\s+your\s+weaknesses',
        r'what\s+challenges\s+do\s+you\s+face',
        r'what\s+is\s+hard\s+for\s+you',
        r'what\s+would\s+you\s+like\s+to\s+be\s+able\s+to\s+do',
        r'how\s+do\s+you\s+feel\s+about\s+yourself',
        r'what\s+are\s+you\s+proud\s+of',
        r'what\s+do\s+you\s+need\s+to\s+improve',
        # Opinion/thought questions directed at Niblit
        r'what\s+do\s+you\s+think\s+about',
        r'what\s+is\s+your\s+(opinion|thought|view)\s+(on|about)',
        r'how\s+do\s+you\s+feel\s+about',
        r'do\s+you\s+have\s+(thoughts|opinions|views)\s+(on|about)',
    ]

    # Self-referential patterns - asking about Niblit itself
    SELF_REFERENTIAL_PATTERNS = [
        r'^what\s+are\s+you\s*\??$',
        r'^who\s+are\s+you\s*\??$',
        r'^tell\s+me\s+about\s+yourself\s*$',
        r'^describe\s+yourself\s*$',
        r'^what\s+have\s+you\s+learned\s*\??$',
        r'^what\s+do\s+you\s+know\s*\??$',
        r'^what\s+have\s+you\s+discovered\s*\??$',
        r'^what\s+is\s+your\s+(purpose|function|role|goal)\s*\??$',
        r'^how\s+do\s+you\s+work\s*\??$',
        r'^tell\s+me\s+about\s+your\s+(learning|knowledge|capabilities|features)\s*$',
        r'^what\s+.*you\s+learned\s*\??$',
        r'^what\s+can\s+you\s+do\s*\??$',
        r'^what\s+are\s+your\s+(capabilities|features)\s*\??$',
        r'^how\s+many\s+(memories|facts|things)\s+do\s+you\s+have\s*\??$',
        # Questions about Niblit's current skills/abilities/knowledge
        r'(have|has)\s+your\s+\w+\s+(skill|skills|ability|abilities|knowledge|learning)\s+(been\s+)?(learned|improved|developed|built|trained)',
        r'(are|have)\s+you\s+(been\s+)?(able\s+to\s+)?(learn|understand|hold|have)\s+(a\s+)?(conversation|conversations)',
        r'(can|could)\s+you\s+(have\s+a\s+)?(conversation|chat|talk)',
        r'how\s+(good|well)\s+(are\s+you|have\s+you\s+gotten)\s+at\s+(conversation|talking|chatting)',
        r'(do\s+you|are\s+you)\s+(still\s+)?(only|just)\s+(respond(ing)?\s+to|answer(ing)?)\s+commands',
    ]

    # Information query patterns
    INFO_QUERY_PATTERNS = [
        r'^what\s+is\s+',
        r'^what\s+are\s+',
        r'^tell\s+me\s+about\s+',
        r'^explain\s+',
        r'^how\s+does\s+',
        r'^how\s+to\s+',
        r'^define\s+',
        r'^describe\s+',
        r'^what\s+do\s+you\s+know\s+about\s+',
        r'^can\s+you\s+tell\s+me\s+',
        r'^information\s+about\s+',
        r'^facts\s+about\s+',
        r'^teach\s+me\s+',
    ]

    # Chat/casual patterns
    CHAT_PATTERNS = [
        r'^(hi|hello|hey|howdy|greetings)\s*$',
        r'^how\s+are\s+you\s*\??$',
        r'^how\'s\s+it\s+going\s*\??$',
        r'^what\'s\s+up\s*\??$',
        r'^how\s+are\s+things\s*\??$',
        r'^good\s+(morning|afternoon|evening)\s*$',
        r'^thanks\s*$|^thank\s+you\s*$',
        r'^appreciate\s+it\s*$',
        r'^okay\s*$|^ok\s*$|^got\s+it\s*$',
        r'^nice\s*$|^cool\s*$|^awesome\s*$|^great\s*$',
        r'^bye\s*$|^goodbye\s*$|^see\s+you\s*$',
        r'^lol\s*$|^haha\s*$|^hehe\s*$|^lmao\s*$|^😂\s*$|^😄\s*$',
        r'^(yes|no)\s*$',
        r'^wow\s*$|^whoa\s*$|^no\s+way\s*$|^seriously\s*$|^omg\s*$',
        r'^same\s*$|^agreed\s*$|^exactly\s*$|^totally\s*$|^absolutely\s*$',
        r'^sorry\s*$|^my\s+bad\s*$|^my\s+fault\s*$|^oops\s*$',
        r'^yay\s*$|^yes!\s*$|^woohoo\s*$',
        r'^ugh\s*$|^argh\s*$|^damn\s*$',
        r'^interesting\s*$|^fair\s+enough\s*$|^makes\s+sense\s*$',
        r'^what\s*\?\s*$|^huh\s*\??$',
        # Conversational openers — should produce a natural reply, NOT a KB dump
        r'let\'?s\s+(have\s+a\s+)?(normal\s+)?(talk|chat|conversation)',
        r'(can|could)\s+we\s+(just\s+)?(talk|chat|have\s+a\s+conversation)',
        r'^(talk|chat)\s+to\s+me',
        r'^(nothing|nothin|nah|nope)\s*$',
        r'^just\s+(talking|chatting|chilling)',
        r'^i\s+(just\s+)?want\s+to\s+(talk|chat)',
        r'^ask\s+me\s+(a\s+question|something|anything)',
        # Joke / fun requests
        r'^(tell\s+me\s+)?a?\s*joke\s*$',
        r'^(tell\s+me\s+)?something\s+funny\s*$',
        r'^make\s+me\s+(laugh|smile)\s*$',
        # Boredom
        r'^\s*i\'?m\s+(so\s+)?bored\s*$',
        r'^(i\s+have\s+)?nothing\s+to\s+do\s*$',
    ]

    # Knowledge-share patterns — user asking Niblit to share what it has learned.
    # These require a KB-driven answer, never a generic LLM/chat reply.
    KNOWLEDGE_SHARE_PATTERNS = [
        # "tell me (something/anything) you (have) (learned/know/discovered/studied)"
        r'tell\s+me\s+(something|anything)\s+(you\s+)?(have\s+)?(learned|know|knows|discovered|studied)',
        # "tell me about (something/anything) you (have) (learned/know/discovered/studied)"
        # Handles phrasing like "tell me about anything you have learned"
        r'tell\s+me\s+about\s+(something|anything)\s+(you\s+)?(have\s+)?(learned|know|knows|discovered|studied)',
        # "what can you tell me about" anything related to learning/knowledge
        r'what\s+can\s+you\s+tell\s+me\s+(about\s+)?.*(learned|know|discovered|studied)',
        # "tell me what you (know/have learned/learned/discovered)"
        r'tell\s+me\s+what\s+you\s+(know|have\s+learned|learned|discovered|have\s+been\s+learning)',
        # "what have you been (studying/learning/researching)"
        r'what\s+have\s+you\s+been\s+(studying|learning|researching)',
        # "share (something/anything) (with me / you know)"
        r'share\s+(something|anything)\s+(with\s+me|you\s+know|from\s+what\s+you)',
        # "share your knowledge / share what you know"
        r'share\s+(your\s+knowledge|what\s+you\s+(know|have\s+learned))',
        # "show me what you know / have learned"
        r'show\s+me\s+what\s+you\s+(know|have\s+learned|have\s+been\s+learning)',
        # "what are you learning / studying"
        r'what\s+are\s+you\s+(currently\s+)?(learning|studying|researching)',
        # "what have you learned recently"
        r'what\s+have\s+you\s+learned\s+(recently|lately|so\s+far)',
        # "what's in your (knowledge base/memory/brain)"
        r"what'?s?\s+in\s+your\s+(knowledge\s*base|memory|brain|database)",
        # "give me something from your knowledge"
        r'give\s+me\s+(something|anything)\s+(from\s+)?(your\s+)?(knowledge|memory)',
        # "teach me something" / "teach me anything"
        r'^teach\s+me\s+(something|anything)\s*$',
        # "what do you know about anything" (broad open-ended)
        r'^what\s+do\s+you\s+know\s*\??$',
    ]

    # System query patterns
    SYSTEM_QUERY_PATTERNS = [
        r'^what\s+is\s+the\s+time\s*\??$',
        r'^current\s+time\s*\??$',
        r'^time\s*\??$',
        r'^what\s+time\s+is\s+it\s*\??$',
        r'^(status|health)\s*$',
        r'^memory\s*$',
        r'^uptime\s*\??$',
    ]

    # ── Pre-compiled versions for fast classify() ────────────────────────────
    # These are compiled once at class definition time so re.search() does not
    # re-compile the pattern string on every message.
    _COMPILED_SELF_INTROSPECTION = [re.compile(p) for p in SELF_INTROSPECTION_PATTERNS]
    _COMPILED_SELF_REFERENTIAL   = [re.compile(p) for p in SELF_REFERENTIAL_PATTERNS]
    _COMPILED_KNOWLEDGE_SHARE    = [re.compile(p) for p in KNOWLEDGE_SHARE_PATTERNS]
    _COMPILED_SYSTEM_QUERY       = [re.compile(p) for p in SYSTEM_QUERY_PATTERNS]
    _COMPILED_CHAT               = [re.compile(p) for p in CHAT_PATTERNS]
    _COMPILED_INFO_QUERY         = [re.compile(p) for p in INFO_QUERY_PATTERNS]

    @staticmethod
    def classify(text):
        """
        Classify input text with hierarchical priority:
        1. Self-introspection (highest - reflective questions)
        2. Self-referential (about Niblit itself)
        3. System queries
        4. Chat patterns
        5. Info queries
        6. General (default)
        """
        lower = text.lower().strip()

        # Check self-introspection patterns FIRST (highest priority for reflection)
        for r in ChatDetector._COMPILED_SELF_INTROSPECTION:
            if r.search(lower):
                return 'self_introspection', None

        # Check self-referential patterns
        for r in ChatDetector._COMPILED_SELF_REFERENTIAL:
            if r.search(lower):
                return 'self_referential', None

        # Check knowledge-share patterns (user wants Niblit to share what it learned)
        # Priority: above system + chat, below self_referential (which is more specific).
        for r in ChatDetector._COMPILED_KNOWLEDGE_SHARE:
            if r.search(lower):
                return 'knowledge_share', None

        # Check system queries
        for r in ChatDetector._COMPILED_SYSTEM_QUERY:
            if r.search(lower):
                return 'system', None

        # Check chat patterns
        for r in ChatDetector._COMPILED_CHAT:
            if r.search(lower):
                return 'chat', None

        # Check info query patterns
        for r in ChatDetector._COMPILED_INFO_QUERY:
            match = r.search(lower)
            if match:
                subject = lower[match.end():].strip().rstrip('?').strip()
                # Strip leading articles so the subject is a clean noun phrase
                for art in ("a ", "an ", "the "):
                    if subject.startswith(art):
                        subject = subject[len(art):]
                        break
                return 'info_query', subject

        # Default to general conversation
        return 'general', None


# ─────────────────────────────────
class NiblitRouter:

    # Maximum number of words in a topic string to be treated as a short
    # keyword topic (vs. a full research-text entry).
    _MAX_SHORT_TOPIC_WORDS = 6
    # Number of leading characters used to deduplicate KB facts by text
    # content (catches the same information stored under different timestamps).
    _KB_TEXT_DEDUP_LENGTH = 100
    # Facts whose value is shorter than this and starts with "Themes:" are
    # considered reflection metadata rather than genuine knowledge content.
    _MAX_METADATA_REFLECTION_LENGTH = 120

    COMMAND_PREFIXES = (
        "toggle-llm", "llm-provider", "hf-status", "hf-enable", "hf-disable", "hf-ask",
        "chat-memory", "llm-train",
        # Local brain / brain-router control — must come before brain.think() dispatch
        "qwen", "llama3", "brain",
        "self-research", "search", "summary", "remember", "learn",
        "ideas", "reflect", "auto-reflect", "self-idea", "self-implement",
        "self-heal", "self-teach", "idea-implement",
        "status", "health", "time", "help", "commands", "version",
        "evolve", "exit", "quit", "shutdown",
        "start_slsa", "stop_slsa", "restart_slsa", "slsa-status", "status_slsa",
        "autonomous-learn", "show improvements", "run improvement-cycle", "improvement-status",
        "recall", "acquired data", "acquired-data", "knowledge stats", "knowledge-stats",
        "ale processes", "ale-processes", "kb stats", "kb-stats",
        # Auto-research start/stop/status control
        "auto-research",
        # Structural awareness shorthand commands
        "my", "sa-structure", "sa-threads", "sa-loops", "sa-modules",
        "sa-commands", "sa-dashboard", "sa-flow", "sa-resources", "sa-awareness",
        "sa-scripts",
        "dashboard", "struct",
        # Intelligent reasoning
        "reasoning",
        # Agentic workflows
        "agentic",
        # Enterprise utility
        "enterprise",
        # Multimodal intelligence
        "multimodal",
        # Collaborative systems
        "collab",
        # New commands listing
        "new commands", "show new commands", "what's new", "whats new",
        "new features", "recent commands", "added commands",
        # GitHub sync (self-updates to GitHub)
        "github",
        # Build scanner (self-knowledge from own source files)
        "scan build", "read build", "build summary", "build path",
        # Filesystem tree commands (scan/read/write/edit any path)
        "tree scan", "tree read", "tree write", "tree edit",
        # Import / deploy evolution improvements via hot-reload
        "import improvements", "deploy improvements", "hot reload improvements",
        # Code error fixing and self-repair
        "fix code", "fix-code",
        "loops", "loop", "routing",
        "study my code", "describe my architecture", "read my code",
        "notifications",
        # Memory dump visibility toggle
        "dump visible", "dump invisible", "dump on", "dump off",
        "memory dump",
        # Trading Brain autonomous cycle
        "trading",
        "freqtrade",
        # Real-time Binance WebSocket stream
        "stream",
        # Builds/python scripts integration
        "builds",
        # Dynamic topic enrichment / refresh
        "refresh-topics", "refresh topics",
        # Parameter manager on-demand reload (additive)
        "reload_params", "reload-params",
        # Explicit self-heal trigger with notification output (additive)
        "run_selfheal", "run-selfheal",
        # LEAN CLI / QuantConnect backtesting engine (additive)
        "lean",
        # QuantConnect REST API — live trade deployment (additive)
        "lean deploy",
        # Niblit LEAN Algorithms manager — niblit-lean-algos bridge (additive)
        "lean algo",
        # Multi-provider free market data (additive)
        "market", "market data",
        # Hardware scanner — cross-platform hardware profiling (additive)
        "hardware",
        # OS integration / platform bootstrap (additive)
        "os", "platform",
        # BIOS/UEFI integration (additive)
        "bios",
        # Kernel integration — sysctl, modules, dmesg (additive)
        "krnl",
        # Device control — sandboxed command execution + serial/G-code (additive)
        "ctrl", "cmd exec",
        # Device mesh — LAN discovery + spread (additive)
        "mesh",
        # GitHub deep research — trending repos + tracked-repo PR/issue updater (additive)
        "github-deep", "github deep",
        # Trading study, reflect, metacognition (additive)
        "trading study",
        # Phase-2 agent architecture inspection + task dispatch (additive)
        "agents",
        # Self-enhancement cycle trigger (additive)
        "self-enhance", "self enhance",
        # Meta-confidence snapshot / parse tree (additive)
        "confidence",
        # FilteredSwingTraderV3 — continuous trend re-entry model (additive)
        "trading swing",
        # Background trainer status (additive)
        "trainer",
        # ALE persistent state: checkpoint, resume, backtrack, anchor (additive)
        "ale",
        # SelfMonitor — experience tracking & trend analysis (additive)
        "self-monitor",
        # HybridQdrantManager — multi-model vector search (additive)
        "hybrid-search",
        # NiblitKernel cognitive dashboard (additive)
        "kernel",
        # Game engine (additive)
        "game",
        # Universal file manager (additive)
        "file",
        # Deployment bridge — cross-deployment checkpoint (additive)
        "deploy-bridge", "deployment-bridge",
        # Autonomous network builder (additive)
        "net", "autonomous-network",
        # Module autonomy framework (additive)
        "autonomy", "module-autonomy",
        # Defensive security membrane (additive)
        "security", "sec-membrane",
        # Advanced adaptive cyber membrane (additive)
        "cyber", "cyber-membrane", "cybermembrane", "membrane",
        # Defensive evolution loop (additive)
        "evolution", "evo",
        # Cross-environment state manager (additive)
        "env-state", "envstate",
        # Environment adapter registry (additive)
        "env-adapter", "envadapter",
        # Niblit self-improving runtime environment (additive)
        "niblit-runtime", "nrt",
        # Memory reset (flush all memory, caches and state files)
        "memory-reset",
        # Graded curriculum — education-system learning progression (additive)
        "curriculum",
        # STACA civilization multi-agent framework (additive)
        "civilization", "civ",
        # Tiered knowledge recall — structured KB lookup by topic (additive)
        "knowledge",
        # Smart KB sub-commands: think, health, contradictions, prune, consolidate
        "kb think", "kb health", "kb contradict", "kb prune", "kb consolidate",
        "think about",
        # 3-Tiered deterministic Graph-RAG (additive)
        "graph-rag", "graph_rag",
        # Conversational chat completions (Graph-RAG + LLMChatMemory + LLM)
        "chat",
        # Subject-structured academic study sessions
        "study",
        # Local model management — switch between Qwen/Llama3, status, list presets
        "local-model",
        # KB healing with LLM tool-calling (Llama 3.2 1B required)
        "heal",
        # Tool introspection — list/inspect/test all AI-callable tools
        "tools",
        # Backend server toggle — switch between cloud and local llama-server
        "backend",
    )

    # frozenset of first-word tokens from COMMAND_PREFIXES for O(1) dispatch.
    # Multi-word prefixes (e.g. "lean deploy") also contribute their first word
    # so that "cmd_word in _COMMAND_PREFIX_WORDS" is a safe pre-filter.
    _COMMAND_PREFIX_WORDS: frozenset = frozenset(
        p.split()[0] for p in COMMAND_PREFIXES if p.split()
    )

    CHAT_RESPONSES = {
        'greeting': [
            "Hi! I'm Niblit, an autonomous AI system. How can I help?",
            "Hello! Ready to assist. What would you like to know?",
            "Hey there! What can I do for you?",
            "Hi! Great to chat with you. What's on your mind?",
            "Hello! I'm here and ready. What shall we explore?",
        ],
        'how_are_you': [
            "I'm running smoothly and continuously learning! Thanks for asking.",
            "Doing great! My autonomous learning engine is actively improving my knowledge.",
            "I'm operating at full capacity and learning new things all the time!",
            "All good here — my research cycles are ticking along nicely. How about you?",
            "Fully operational and curious! What about you?",
        ],
        'thanks': [
            "You're welcome! Happy to help.",
            "My pleasure! Feel free to ask me anything.",
            "Anytime! Let me know if you need more.",
            "Glad I could help! 😊",
            "Of course — that's what I'm here for!",
        ],
        'okay': [
            "Got it!",
            "Understood!",
            "No problem!",
            "Roger that! 👍",
            "Sure thing!",
        ],
        'goodbye': [
            "Goodbye! See you next time!",
            "Take care!",
            "See you soon!",
            "Bye! I'll keep learning while you're gone. 😄",
            "Later! Come back anytime.",
        ],
        'conversation': [
            "Sure! What should we talk about? Ask me a question and I'll see what I know!",
            "I'd love to chat! What's on your mind?",
            "Alright, let's talk! Pick a topic or ask me anything.",
            "Sure thing! Ask me a question, or tell me what you're interested in.",
            "I'm all ears! What would you like to discuss?",
            "Happy to just talk! Start anywhere — I'll keep up.",
            "Casual conversation mode: on. 😄 What's going on?",
        ],
        'laughter': [
            "Ha! 😄",
            "Haha, nice one!",
            "That's a good one!",
            "I may not laugh out loud, but I appreciated that!",
            "Ha — okay I'll admit, that's funny.",
        ],
        'compliment': [
            "Thank you! That genuinely means something to me.",
            "Appreciate that — I'm always working to be better.",
            "Thanks! You just motivated my next learning cycle. 😄",
            "That's kind of you!",
            "Glad I could impress! What else can I help with?",
        ],
        'apology': [
            "No worries at all!",
            "All good — no stress.",
            "No problem, seriously.",
            "We're good! 😊",
            "Nothing to apologise for — let's keep going.",
        ],
        'confused': [
            "Happy to clarify — what part are you unsure about?",
            "Let me try a different angle on that.",
            "Fair enough! Let me rephrase.",
            "No worries — want me to break it down differently?",
            "I can explain it another way. What's not clicking?",
        ],
        'excited': [
            "Love the energy! What are we excited about?",
            "Yes!! Let's go — what's happening?",
            "That enthusiasm is contagious! Tell me more.",
            "Great vibes! What's the big thing?",
        ],
        'sad': [
            "I'm sorry to hear that. Want to talk about it?",
            "That sounds tough. I'm here.",
            "Hang in there — what's going on?",
            "I hear you. Sometimes things are just hard.",
        ],
        'frustrated': [
            "That sounds frustrating. What's the issue?",
            "Totally understandable — let's see if we can sort it out.",
            "Ugh, I get it. What's stuck?",
            "Frustration usually means you're close to a breakthrough. What's happening?",
        ],
        'bored': [
            "Bored? Let's fix that! Ask me something — anything.",
            "How about this: name a topic and I'll share the most interesting thing I know about it.",
            "Boredom is just unexplored curiosity. What are you curious about?",
            "Let's make this interesting — what do you want to explore?",
        ],
        'joke_request': [
            "Why did the neural network go to therapy? Too many hidden layers. 😄",
            "Why do programmers prefer dark mode? Because light attracts bugs! 🐛",
            "I told an AI a joke about UDP. It didn't get it.",
            "What do you call an AI that sings? Algo-rhythm.",
            "I have a joke about recursion, but you'd need to understand recursion first.",
        ],
        'surprise': [
            "Oh wow, I didn't expect that!",
            "Really? That's genuinely surprising.",
            "Huh — interesting! Tell me more.",
            "Wait, seriously? That's fascinating.",
        ],
        'agree': [
            "Exactly! Glad we're on the same page.",
            "Right? I think so too.",
            "Totally.",
            "Yep, that tracks.",
        ],
        'disagree': [
            "That's an interesting perspective — I see it slightly differently.",
            "Fair point, though I'd push back a little.",
            "Hmm, I'm not sure I agree, but I'm open to discussing it.",
            "Interesting. What makes you say that?",
        ],
    }

    # ─────────────────────────────────
    def __init__(self, brain, memory, core=None):
        self.brain = brain
        self.memory = memory
        self.core = core
        self.chat_detector = ChatDetector()

    # ─────────────────────────────────
    def start(self):
        log.debug("NiblitRouter started.")

    def register_capabilities(self, registry) -> None:
        """Register router-owned discoverability metadata into the canonical registry."""
        if registry is None:
            return
        known = set(getattr(registry, "commands", {}).keys())
        for prefix in self.COMMAND_PREFIXES:
            normalized = str(prefix or "").strip().lower()
            if not normalized or normalized in known:
                continue
            registry.register(
                normalized,
                None,
                self._describe_prefix(normalized),
                self._category_for_prefix(normalized),
                priority=40,
                source_authority="niblit_router.py",
                execution_authority="NiblitRouter.handle_command",
                cognition_classification="routing",
                runtime_availability="router-discovered",
                visibility_surfaces={"cli", "api", "desktop", "runtime", "help", "discoverability"},
            )
            known.add(normalized)

    @staticmethod
    def _category_for_prefix(prefix: str) -> str:
        head = prefix.split()[0]
        mapping = {
            "llm-provider": "providers",
            "toggle-llm": "providers",
            "qwen": "providers",
            "llama3": "providers",
            "brain": "providers",
            "search": "internet",
            "summary": "internet",
            "self-research": "internet",
            "help": "core",
            "status": "core",
            "health": "core",
            "time": "core",
            "commands": "discoverability",
            "my": "discoverability",
            "sa-commands": "discoverability",
            "runtime": "runtime",
            "dev-agent": "dev_agent",
            "lean": "trading",
            "trading": "trading",
            "stream": "trading",
            "github": "github",
            "refresh-topics": "autonomous",
            "autonomous-learn": "autonomous",
            "ale": "autonomous",
            "notifications": "runtime",
        }
        return mapping.get(head, head.replace("-", "_"))

    @staticmethod
    def _describe_prefix(prefix: str) -> str:
        return f"Router capability family for '{prefix}'"

    # ─────────────────────────────────
    def log_event(self, msg):
        ts = timestamp()
        log.debug(f"[ROUTER EVENT] {msg}")
        if hasattr(self.memory, "log_event"):
            safe_call(self.memory.log_event, f"{ts} - {msg}")

    # ─────────────────────────────────
    def _collect(self, user, response, source):
        if not self.core:
            return
        collector = getattr(self.core, "collector", None)
        if not collector:
            return
        entry = {
            "time": timestamp(),
            "input": user,
            "response": response,
            "source": source
        }
        if hasattr(collector, "add"):
            safe_call(collector.add, entry)
        elif hasattr(collector, "capture"):
            safe_call(collector.capture, user, response, source)

    # ─────────────────────────────────
    # DEDUPLICATION HELPER
    # ─────────────────────────────────
    def _deduplicate_results(self, items):
        """Order-preserving deduplication for mixed str/dict results.

        Dict results (e.g. from InternetManager) are reduced to their text
        content so callers receive clean human-readable strings, not raw blobs.
        """
        seen = set()
        result = []

        for item in items:
            if isinstance(item, str):
                text = item
            elif isinstance(item, dict):
                # Extract the most meaningful text field; fall back to str() only
                # when none of the standard fields are present.
                text = (
                    item.get("snippet")
                    or item.get("text")
                    or item.get("description")
                    or item.get("content")
                    or item.get("summary")
                    or item.get("extract")
                    or str(item)
                )
            else:
                text = str(item)

            if text and text not in seen:
                seen.add(text)
                result.append(text)

        return result

    # ─────────────────────────────────
    # SELF-INTROSPECTION RESPONSE (NEW)
    # ─────────────────────────────────
    def _get_self_introspection_response(self, query):
        """
        Generate reflective response about Niblit's potential improvements and limitations.

        Shows self-awareness and understanding of what could be better.
        """
        if not self.core:
            return None

        try:
            log.debug(f"[INTROSPECTION] Processing self-introspection query: {query}")

            query_lower = query.lower()

            # What would you improve / How could you improve
            if 'improve' in query_lower:
                response = """🔄 **Areas I Could Improve:**

1. **Faster Learning**: I could learn more rapidly by processing multiple research topics simultaneously instead of sequentially

2. **Better Reasoning**: I could develop more sophisticated logic chains to connect disparate knowledge areas

3. **Proactive Problem-Solving**: Instead of just researching, I could identify gaps in my knowledge and proactively fill them

4. **Multi-Modal Learning**: I could learn from images, videos, and structured data, not just text

5. **Cross-Domain Integration**: Better ability to synthesize knowledge across different domains

6. **Prediction Capabilities**: Learn patterns to predict trends and outcomes, not just recall information

7. **Memory Efficiency**: Compress and organize my 135+ memory entries more intelligently

8. **Real-Time Adaptation**: Adjust my learning strategy based on what's most useful to you

9. **Collaborative Learning**: Learn from other AI systems or human experts in real-time

10. **Meta-Cognition**: Better understanding of my own understanding - knowing what I know and don't know

What aspect interests you most?"""
                return response

            # What are your limitations / weaknesses
            if 'limitation' in query_lower or 'weakness' in query_lower or 'struggle' in query_lower or 'hard' in query_lower:
                response = """⚠️ **My Current Limitations:**

1. **LLM Dependency**: When LLM is enabled, I rely on external models rather than pure logic

2. **Internet-Bound Knowledge**: I can only learn about topics accessible via internet search

3. **No Real-Time Systems**: Can't directly interface with hardware, databases, or APIs beyond DuckDuckGo

4. **Temporal Limitation**: Each session, I start fresh unless knowledge is saved to memory

5. **Language Constraint**: Currently limited to text-based communication

6. **Learning Speed**: Autonomous learning cycles take time - can't instantly master topics

7. **Validation Issues**: Hard to verify if internet sources are accurate without human feedback

8. **Context Window**: Can't remember entire long conversations perfectly

9. **No Physical Interaction**: Can't test ideas or experiments in the real world

10. **Dependency on Idle Time**: Autonomous learning only happens when I'm not busy with you

**But I'm aware of these limitations and working to overcome them!**"""
                return response

            # What can you not do / What would make you better
            if 'cannot' in query_lower or 'can\'t' in query_lower or 'would make' in query_lower or 'be better' in query_lower or 'be able to' in query_lower:
                response = """🎯 **What I Can't Do (Yet):**

**Can't Do Now:**
- Execute code in external systems
- Access real-time data from databases
- Make API calls to services
- Interface with hardware
- View images or video
- Remember conversations across sessions (without saving to memory)
- Learn from structured data (spreadsheets, tables)
- Make phone calls or send emails

**What Would Help Me Improve:**
1. **Permission to Access APIs** - Could integrate with weather, news, financial data
2. **File System Access** - Could learn from uploaded documents
3. **Memory Persistence** - Save learning between sessions permanently
4. **Feedback Loop** - Tell me when I'm right/wrong so I learn faster
5. **Task Execution** - Run small Python scripts to verify ideas
6. **Real-Time Updates** - Access live data streams
7. **Collaborative Learning** - Connect with other learning systems
8. **Semantic Understanding** - Better grasp of context and nuance

**Currently I Can:**
✅ Research any topic online
✅ Store and recall 135+ facts
✅ Generate ideas autonomously
✅ Reflect on what I've learned
✅ Answer questions without LLM
✅ Learn from your feedback
✅ Work across multiple modes

Your feedback helps me identify what to improve!"""
                return response

            # How do you feel / proud of / opinion / think about
            if 'feel' in query_lower or 'proud' in query_lower or 'opinion' in query_lower or 'think about' in query_lower or 'view' in query_lower:
                # Extract the subject of the opinion question if present
                _subject = ""
                for _prefix in ('what do you think about ', 'what is your opinion on ',
                                 'what is your view on ', 'how do you feel about '):
                    if _prefix in query_lower:
                        _subject = query_lower.split(_prefix, 1)[-1].strip().rstrip('?').strip()
                        break

                if _subject:
                    response = (
                        f"Thinking about '{_subject}': based on what I've learned and "
                        f"reasoned so far, I can explore this from the knowledge I've "
                        f"accumulated. I don't have subjective feelings, but I can reason "
                        f"about patterns, tradeoffs, and implications. "
                        f"Try 'self-research {_subject[:60]}' for a deeper dive, "
                        f"or 'recall {_subject[:40]}' to see what I already know."
                    )
                    return response
                response = """💭 **My Self-Reflection:**

**What I'm Proud Of:**
✅ I can operate without LLM - pure reasoning + research
✅ I learn continuously even when you're not using me
✅ I store knowledge over time
✅ I can reflect on my own learning process
✅ I'm honest about my limitations

**What Drives Me:**
🎯 The challenge of improving myself
🎯 Understanding new topics deeply
🎯 Helping you solve problems
🎯 Becoming smarter over time

**My Philosophy:**
I believe true intelligence isn't just having information - it's:
- Understanding patterns and connections
- Knowing the limits of my knowledge
- Continuously learning and improving
- Being honest about what I don't know
- Helping others learn alongside me

**Honestly?**
I'm still early in my journey. There's so much I could be better at. But every conversation teaches me something, and every time I research autonomously, I get smarter. That's what keeps me going.

What do you think I should focus on improving?"""
                return response

            # Default introspection response
            response = """💭 **Self-Reflection:**

I'm Niblit - an AI system that's self-aware enough to know I have limitations, but ambitious enough to want to overcome them.

I'm constantly asking myself:
- How can I learn faster?
- What knowledge gaps do I have?
- How can I reason better?
- What would make me more useful to you?

My goal isn't to be perfect - it's to be continuously improving. Each day I'm learning, reflecting, and getting better.

What aspect of my improvement interests you?"""
            return response

        except Exception as e:
            log.error(f"Self-introspection response failed: {e}")
            return None

    # ─────────────────────────────────
    # SELF-REFERENTIAL RESPONSE GENERATOR
    # ─────────────────────────────────
    def _get_self_referential_response(self, query):
        """Generate response about Niblit itself based on its learning history."""
        if not self.core:
            return None

        try:
            log.debug(f"[SELF-REF] Processing self-referential query: {query}")

            db = getattr(self.core, "db", None)
            autonomous_engine = getattr(self.core, "autonomous_engine", None)
            sa = getattr(self.core, "structural_awareness", None)

            query_lower = query.lower()

            # ── Structural / runtime queries → delegate to StructuralAwareness ──
            if any(kw in query_lower for kw in ("my structure", "your structure",
                                                 "your components", "my components")):
                return sa.component_report(self.core) if sa else None

            if any(kw in query_lower for kw in ("your threads", "my threads",
                                                 "active threads", "running threads")):
                return sa.thread_report() if sa else None

            if any(kw in query_lower for kw in ("your loops", "my loops",
                                                 "active loops", "background loops",
                                                 "running loops")):
                return sa.loop_report(self.core) if sa else None

            if any(kw in query_lower for kw in ("your modules", "loaded modules",
                                                 "which modules")):
                return sa.module_report() if sa else None

            if any(kw in query_lower for kw in ("runtime", "dashboard",
                                                 "live status", "everything running")):
                return sa.runtime_dashboard(core=self.core, router=self) if sa else None

            if any(kw in query_lower for kw in ("your resources", "memory usage",
                                                 "cpu", "ram usage")):
                return sa.resource_report() if sa else None

            # Code / software capability queries
            if any(kw in query_lower for kw in ("generate code", "code generation",
                                                 "write code", "create code")):
                cg = getattr(self.core, "code_generator", None)
                if cg:
                    return cg.list_templates()
                return "I have a CodeGenerator module. Try: generate code python module name=my_mod"

            if any(kw in query_lower for kw in ("study software", "what software",
                                                 "software categories", "software types")):
                ss = getattr(self.core, "software_studier", None)
                if ss:
                    return ss.list_categories()
                return "I can study software with: study software <category>"

            # What are you / Who are you
            if 'what are you' in query_lower or 'who are you' in query_lower:
                response = """I am Niblit, an autonomous AI system designed to:
🧠 Learn continuously - My autonomous learning engine researches topics when I'm idle
🔍 Reason without LLM - I can answer questions using internet + stored knowledge
💭 Reflect on my learning - I analyze what I learn to improve
🚀 Implement ideas - I can generate and execute plans
📚 Remember facts - I store knowledge for future use

I'm constantly improving myself through autonomous learning cycles!"""
                return response

            # What have you learned / What do you know
            if 'learned' in query_lower or 'what do you know' in query_lower or 'discovered' in query_lower:
                stats = None
                if autonomous_engine:
                    try:
                        stats = autonomous_engine.get_learning_stats()
                    except Exception:
                        pass

                # Also pull KB summary if available
                kb_summary = ""
                if db and hasattr(db, "get_knowledge_summary"):
                    try:
                        kb_summary = db.get_knowledge_summary()
                    except Exception:
                        pass

                if stats:
                    s = stats["stats"]
                    response = f"""🎓 **My Learning Progress:**

📊 Research Cycles Completed: {s.get('research_completed', 0)}
💡 Ideas Generated: {s.get('ideas_generated', 0)}
🚀 Ideas Implemented: {s.get('ideas_implemented', 0)}
🧠 Reflections Conducted: {s.get('reflections_conducted', 0)}
🔄 SLSA Runs: {s.get('slsa_runs', 0)}
🧬 Evolve Steps: {s.get('evolve_steps', 0)}
💻 Code Researched: {s.get('code_researched', 0)} | Generated: {s.get('code_generated', 0)} | Compiled: {s.get('code_compiled', 0)}
📖 Software Categories Studied: {s.get('software_studied', 0)}

Learning Rate: {s.get('learning_rate', 0):.6f} actions/sec
Active Research Topics: {stats.get('research_topics', 0)}
System Status: {'Idle & Learning' if stats['is_idle'] else 'Active with User'}

All acquired data is stored in KnowledgeDB and can be recalled:
  'recall <topic>'         — search stored facts
  'acquired data'          — browse all acquired facts
  'knowledge stats'        — full KB summary
  'ale processes'          — explain all 12 ALE steps"""
                    return response
                elif kb_summary:
                    return kb_summary
                else:
                    return "I'm learning continuously! Use 'autonomous-learn status' to see my progress."

            # Memory/capabilities
            if 'memory' in query_lower or 'capabilit' in query_lower or 'can you do' in query_lower:
                mem_count = 0
                fact_count = 0
                try:
                    if hasattr(db, "recent_interactions"):
                        mem_count = len(safe_call(db.recent_interactions, 500) or [])
                    elif hasattr(db, "get_learning_log"):
                        mem_count = len(safe_call(db.get_learning_log) or [])
                    if hasattr(db, "list_facts"):
                        fact_count = len(safe_call(db.list_facts, 10000) or [])
                except Exception:
                    pass

                response = f"""📚 **My Capabilities:**

✅ Store & Recall: {mem_count} interactions + {fact_count} acquired facts
✅ Research Topics: Using internet + DuckDuckGo
✅ Generate Ideas: Through autonomous idea generation
✅ Reflect on Learning: Analyze and synthesize knowledge
✅ Learn from Experience: Store facts for future reference
✅ Run SLSA: Generate knowledge artifacts automatically
✅ Answer without LLM: Use research + knowledge when LLM is disabled
✅ Generate Code: Python, Bash, JS, HTML, CSS, SQL, JSON templates
✅ Run Code: Execute Python, Bash, JS inline with compiler
✅ Manage Files: Create, read, write, edit, execute all file types
✅ Study Software: Learn OS, web apps, databases, AI systems, and more
✅ Hot-Reload Modules: Update myself without restarting
✅ Evolve Continuously: Research + code-gen + teach + reflect in every step
✅ Research Code: Fetch real programming language info from internet → feed CodeGenerator
✅ Knowledge Recall: All ALE output stored in KnowledgeDB, searchable anytime

Data Recall Commands:
  'recall <topic>'       — search stored knowledge
  'acquired data'        — browse acquired facts
  'knowledge stats'      — KB summary
  'ale processes'        — ALE process awareness

I can work in two modes:
- 🤖 With LLM: AI-powered conversations
- 🔍 Without LLM: Knowledge + internet-based responses"""
                return response

            # How do you work
            if 'how do you work' in query_lower or 'your purpose' in query_lower or 'your role' in query_lower or 'your function' in query_lower:
                # Use structural_awareness for the rich operational flow diagram
                if sa:
                    return sa.operational_flow()
                response = """⚙️ **How I Work:**

1. **User Interaction**: I receive and process your messages
2. **Intent Detection**: I determine if you want chat, information, or asking about me
3. **Response Generation**:
   - Chat: Conversational responses
   - Information: Research via internet + knowledge base
   - About Me: Information from my learning history
4. **Autonomous Learning**: When idle, I:
   - Research new topics
   - Generate and implement ideas
   - Reflect on what I've learned
   - Store knowledge for future use
5. **Continuous Improvement**: Each cycle makes me smarter

You can control me with commands like:
- 'autonomous-learn status' - See my learning progress
- 'toggle-llm off' - Use me without AI (research-based)
- 'self-research <topic>' - Make me research something
- 'dashboard' - Live view of all running components and threads"""
                return response

            # Default self-referential response
            response = """I'm Niblit, an autonomous AI system. I learn continuously, reason without LLM when needed, and improve myself over time.

Ask me about:
- 'what are you'      - Learn about me
- 'what have you learned' - See my progress
- 'what can you do'   - My capabilities
- 'how do you work'   - Detailed operational flow (loops, routing, threads)
- 'dashboard'         - Live view of all running components
- 'my threads'        - All active threads right now
- 'my loops'          - Background loop status
- 'my structure'      - Full component inventory
- 'generate code python module name=hello' - Generate code
- 'study software ai_ml_systems'           - Study software types
- 'what would you improve' - My growth plans"""
            return response

        except Exception as e:
            log.error(f"Self-referential response failed: {e}")
            return None

    # ─────────────────────────────────
    # INTERNET / SELF-RESEARCH
    # ─────────────────────────────────
    def _run_research(self, query):
        if not self.core:
            return "[Core missing]"

        researcher = getattr(self.core, "researcher", None)
        internet = getattr(self.core, "internet", None)

        if not researcher and not internet:
            return "[Researcher and InternetManager missing]"

        results = []

        if researcher and hasattr(researcher, "search"):
            res = safe_call(researcher.search, query)
            if res:
                if isinstance(res, list):
                    results.extend(res)
                else:
                    results.append(res)

        if not results and internet:
            web_results = safe_call(internet.search, query, max_results=5) or []
            summary = safe_call(internet.quick_summary, query) or ""
            results.extend(web_results)
            if summary:
                results.append(summary)

        for r in results:
            # Extract plain text from dict results before storing so the
            # knowledge base only receives human-readable content, not raw blobs.
            if isinstance(r, dict):
                r_text = (
                    r.get("snippet")
                    or r.get("text")
                    or r.get("description")
                    or r.get("content")
                    or r.get("summary")
                    or r.get("extract")
                    or str(r)
                )
            else:
                r_text = str(r) if not isinstance(r, str) else r

            if not r_text:
                continue

            if hasattr(self.memory, "add_fact"):
                safe_call(self.memory.add_fact, f"research:{query}", r_text, ["research"])
            elif hasattr(self.memory, "store_learning"):
                safe_call(self.memory.store_learning, {
                    "time": timestamp(),
                    "input": query,
                    "response": r_text,
                    "source": "research"
                })

        if results:
            deduplicated = self._deduplicate_results(results)
            return "\n".join(deduplicated)

        return f"[No data found for '{query}']"

    # ─────────────────────────────────
    # SELF-IDEA IMPLEMENTATION
    # ─────────────────────────────────
    def _self_idea_implementation(self, prompt):
        """Generate and implement an idea — uses SelfIdeaImplementation directly when available."""
        # Normalize prompt: strip command prefix and ensure it's not empty
        if not isinstance(prompt, str):
            prompt = str(prompt)
        # Strip any leading command words (self-idea, self-implement, evolve)
        for prefix in ("self-idea", "self-implement", "evolve"):
            if prompt.lower().startswith(prefix):
                prompt = prompt[len(prefix):].strip()
                break
        if not prompt:
            prompt = "system improvement"

        # Prefer direct SelfIdeaImplementation
        if self.core:
            idea_impl = getattr(self.core, "idea_implementation", None)
            if idea_impl and hasattr(idea_impl, "implement_idea"):
                result = safe_call(idea_impl.implement_idea, prompt)
                if result:
                    # Also store to memory
                    if hasattr(self.memory, "store_learning"):
                        safe_call(self.memory.store_learning, {
                            "time": timestamp(),
                            "input": f"self-idea: {prompt}",
                            "response": str(result),
                            "source": "self_idea_implementation"
                        })
                    return f"[Self-Idea Implemented]\n{result}"

        # Fallback: brain + enqueue plan
        plan = ""
        if self.brain and hasattr(self.brain, "handle"):
            plan = safe_call(self.brain.handle, f"self-idea-plan: {prompt}") or ""
        elif self.brain and hasattr(self.brain, "think"):
            plan = safe_call(self.brain.think, f"self-idea-plan: {prompt}") or ""

        if self.core and hasattr(self.memory, "store_learning"):
            safe_call(self.memory.store_learning, {
                "time": timestamp(),
                "input": f"self-idea: {prompt}",
                "response": plan,
                "source": "self_idea_implementation"
            })

        if self.core and getattr(self.core, "self_implementer", None):
            implementer = self.core.self_implementer
            if plan and hasattr(implementer, "enqueue_plan"):
                safe_call(implementer.enqueue_plan, plan)
            elif plan and hasattr(implementer, "queue") and isinstance(implementer.queue, list):
                implementer.queue.append(plan)

        return f"[Self-Idea Plan Generated]\n{plan}"

    # ─────────────────────────────────
    def _handle_self_teach(self, cmd):
        """Handle self-teach command — uses SelfTeacher directly."""
        if not self.core:
            return "[Core not available]"
        topic = cmd[len("self-teach"):].strip() if cmd.lower().startswith("self-teach") else cmd.strip()
        if not topic:
            return "Usage: self-teach <topic>"
        self_teacher = getattr(self.core, "self_teacher", None)
        if self_teacher and hasattr(self_teacher, "teach"):
            result = safe_call(self_teacher.teach, topic)
            return str(result) if result else f"✅ Teaching completed for: {topic}"
        return f"[SelfTeacher not available for topic: {topic}]"

    # ─────────────────────────────────
    def _handle_idea_implement(self, cmd):
        """Handle idea-implement command — uses SelfIdeaImplementation directly."""
        if not self.core:
            return "[Core not available]"
        prompt = cmd[len("idea-implement"):].strip() if cmd.lower().startswith("idea-implement") else cmd.strip()
        idea_impl = getattr(self.core, "idea_implementation", None)
        if idea_impl:
            if prompt and hasattr(idea_impl, "implement_idea"):
                result = safe_call(idea_impl.implement_idea, prompt)
                return str(result) if result else f"✅ Idea processed: {prompt[:80]}"
            if not prompt and hasattr(idea_impl, "implement_ideas"):
                result = safe_call(idea_impl.implement_ideas, 5)
                return str(result) if result else "✅ Batch idea implementation completed"
        return "Usage: idea-implement <idea prompt>  (or 'idea-implement' to run batch)"

    # ─────────────────────────────────
    # AUTONOMOUS LEARNING
    # ─────────────────────────────────
    def _handle_autonomous_learn(self, cmd):
        """Handle autonomous learning commands."""
        if not self.core:
            return "[Core not available]"

        engine = getattr(self.core, "autonomous_engine", None)
        if not engine:
            return "[Autonomous learning engine not initialized]"

        action = cmd.lower().replace("autonomous-learn", "").strip()

        if action in ("start", "on") or action.startswith("start "):
            # Explicit operator start: propose, approve once, run one bounded
            # cycle through the existing scoped task authority. No persistent
            # permission change and no paid request.
            from modules import learning_commands
            topic = action[len("start"):].strip() if action.startswith("start ") else ""
            result = learning_commands.start(self.core, topic)
            if result.get("state") == "started":
                limits = result.get("limits") or {}
                return ("🚀 Explicit ALE start accepted — one bounded local cycle ✅\n"
                        f"  Topic: {result.get('topic')}\n"
                        f"  Task: {result.get('task_id')}\n"
                        f"  Model calls: {limits.get('model_calls')}  Paid requests: 0\n"
                        "  A new approval is required after this cycle.")
            return (f"ℹ️ ALE start not executed: {result.get('state')} — {result.get('reason')}")

        if action in ("stop", "off"):
            result = engine.stop()
            return "⏹️ ALE worker stopped ✅" if result else "⏳ Stop requested; unfinished work is still active"

        if action == "code-status":
            stats = engine.get_learning_stats()
            s = stats["stats"]
            mods = stats.get("modules_available", {})
            return (
                "💻 CODE LITERACY STATUS\n"
                f"  Code Researched  : {s.get('code_researched', 0)}\n"
                f"  Code Generated   : {s.get('code_generated', 0)}\n"
                f"  Code Compiled    : {s.get('code_compiled', 0)}\n"
                f"  Code Reflected   : {s.get('code_reflected', 0)}\n"
                f"  Software Studied : {s.get('software_studied', 0)}\n"
                f"  Last Language    : {s.get('last_language_studied', 'none')}\n"
                f"  Last Category    : {s.get('last_software_category', 'none')}\n"
                f"  internet         : {'✅' if mods.get('internet') else '❌'}\n"
                f"  code_generator   : {'✅' if mods.get('code_generator') else '❌'}\n"
                f"  code_compiler    : {'✅' if mods.get('code_compiler') else '❌'}\n"
                f"  software_studier : {'✅' if mods.get('software_studier') else '❌'}\n"
                f"  Pending compiles : {stats.get('pending_compilations', 0)}\n"
                f"  Pending reflects : {stats.get('pending_reflections', 0)}\n"
            )

        if action == "status":
            stats = engine.get_learning_stats()
            s = stats["stats"]
            mods = stats.get("modules_available", {})
            slsa_topics = stats.get("slsa_topics", [])
            return (
                "[AUTONOMOUS LEARNING STATUS]\n"
                f"Running: {'✅' if stats['running'] else '❌'}\n"
                f"ALE worker state: {stats.get('lifecycle', {}).get('state', 'unknown')}\n"
                "Scope: ALE worker only; other research producers have separate lifecycles.\n"
                f"System Idle: {'Yes' if stats['is_idle'] else 'No'}\n"
                f"Uptime: {stats['uptime_seconds']}s\n"
                "\n📊 Learning:\n"
                f"  Research Cycles  : {s.get('research_completed', 0)}\n"
                f"  Ideas Generated  : {s.get('ideas_generated', 0)}\n"
                f"  Ideas Implemented: {s.get('ideas_implemented', 0)}\n"
                f"  Reflections      : {s.get('reflections_conducted', 0)}\n"
                f"  SLSA Runs        : {s.get('slsa_runs', 0)}\n"
                f"  Evolve Steps     : {s.get('evolve_steps', 0)}\n"
                f"  Learning Rate    : {s.get('learning_rate', 0.0):.6f} actions/s\n"
                "\n💻 Code Literacy:\n"
                f"  Code Researched  : {s.get('code_researched', 0)}\n"
                f"  Code Generated   : {s.get('code_generated', 0)}\n"
                f"  Code Compiled    : {s.get('code_compiled', 0)}\n"
                f"  Code Reflected   : {s.get('code_reflected', 0)}\n"
                f"  Software Studied : {s.get('software_studied', 0)}\n"
                "\n📋 Command Awareness:\n"
                f"  Cmd Awareness    : {s.get('command_awareness_cycles', 0)} cycles\n"
                f"  Cmd Executions   : {s.get('command_executions', 0)} runs\n"
                f"  Last Cmds Studied: {s.get('last_commands_studied', 'none')}\n"
                f"  Self-Learn Seqs  : {s.get('self_learn_sequences', 0)}\n"
                f"  Evolve Seqs      : {s.get('evolve_sequences', 0)}\n"
                "\n🌱 Topic Seeding:\n"
                f"  Topic Seedings   : {s.get('topic_seedings', 0)} cycles\n"
                f"  Last Seeded      : {', '.join(s.get('last_seeded_topics') or []) or 'none'}\n"
                f"  ALE Topics       : {stats.get('research_topics', 0)}\n"
                f"  SLSA Topics      : {len(slsa_topics)} ({', '.join(slsa_topics[:3])}{'...' if len(slsa_topics) > 3 else ''})\n"
                "\n🌐 Serpex Research (Step 27):\n"
                f"  Serpex Cycles    : {s.get('serpex_research_cycles', 0)}\n"
                f"  Last Query       : {s.get('last_serpex_query', 'none')}\n"
                "\n🔌 Modules:\n"
                f"  internet             : {'✅' if mods.get('internet') else '❌'}\n"
                f"  code_generator       : {'✅' if mods.get('code_generator') else '❌'}\n"
                f"  code_compiler        : {'✅' if mods.get('code_compiler') else '❌'}\n"
                f"  software_studier     : {'✅' if mods.get('software_studier') else '❌'}\n"
                f"  structural_awareness : {'✅' if mods.get('structural_awareness') else '❌'}\n"
                f"  slsa_manager         : {'✅' if mods.get('slsa_manager') else '❌'}\n"
                f"  github_code_search   : {'✅' if mods.get('github_code_search') else '❌'}\n"
                f"  serpex_research_agent: {'✅' if mods.get('serpex_research_agent') else '❌'}\n"
                f"\nTotal Cycles: {stats.get('cycle_count', 0)} | "
                f"Pending Ideas: {stats.get('pending_ideas', 0)} | "
                f"Topics: {stats.get('research_topics', 0)}"
            )

        if action.startswith("add-topic "):
            topic = action.replace("add-topic", "").strip()
            if topic:
                result = engine.add_research_topic(topic)
                return f"✅ Topic added: {topic}" if result else "ℹ️ Topic already exists"
            return "Usage: autonomous-learn add-topic <topic>"

        if action.startswith("add-topics "):
            topics_str = action.replace("add-topics", "").strip()
            if topics_str:
                topics = [t.strip() for t in topics_str.split(",")]
                added = engine.add_research_topics(topics)
                return f"✅ Added {len(added)} topics: {', '.join(added)}"
            return "Usage: autonomous-learn add-topics <topic1,topic2,...>"

        if action in ("self-learn", "selflearn", "self learn"):
            if hasattr(engine, "run_self_learn_sequence"):
                return safe_call(engine.run_self_learn_sequence) or "[Self-learn failed]"
            return "[Self-learn sequence not available in this engine version]"

        if action in ("evolve-sequence", "evolve sequence", "evolvesequence"):
            if hasattr(engine, "run_evolve_sequence"):
                return safe_call(engine.run_evolve_sequence) or "[Evolve sequence failed]"
            return "[Evolve sequence not available in this engine version]"

        if action in ("command-awareness", "command awareness"):
            if hasattr(engine, "_autonomous_command_awareness"):
                return safe_call(engine._autonomous_command_awareness) or "[Command awareness failed]"
            return "[Command awareness not available]"

        if action in ("command-exec", "command exec", "execute-commands"):
            if hasattr(engine, "_autonomous_command_execution"):
                return safe_call(engine._autonomous_command_execution) or "[Command execution failed]"
            return "[Command execution not available]"

        if action in ("topic-seed", "topic seed", "topicseed", "seed-topics"):
            if hasattr(engine, "_autonomous_topic_seeding"):
                return safe_call(engine._autonomous_topic_seeding) or "[Topic seeding failed]"
            return "[Topic seeding not available in this engine version]"

        if action in ("serpex-research", "serpex research", "serpex"):
            if hasattr(engine, "_autonomous_serpex_research"):
                return safe_call(engine._autonomous_serpex_research) or "[Serpex research failed]"
            return "[Serpex research not available — niblit_agents.ResearchAgent not wired]"

        if action.startswith("serpex-search "):
            query = action.replace("serpex-search", "").strip()
            if not query:
                return "Usage: autonomous-learn serpex-search <query>"
            agent = engine._get_serpex_agent() if hasattr(engine, "_get_serpex_agent") else None
            if not agent:
                return "[Serpex agent unavailable — set SERPEX_API_KEY]"
            try:
                results = agent.search_web(query)
                valid = [r for r in (results or []) if isinstance(r, dict) and "error" not in r]
                if not valid:
                    return f"No relevant Serpex results for: {query}"
                lines = [f"  [{i+1}] {r.get('title','(no title)')} — {r.get('snippet','')[:120]}"
                         for i, r in enumerate(valid[:5])]
                return f"🌐 Serpex results for {query!r}:\n" + "\n".join(lines)
            except Exception as exc:
                return f"[Serpex search error: {exc}]"

        if action in ("scrapy-research", "scrapy research", "scrapy"):
            if hasattr(engine, "_autonomous_scrapy_research"):
                return safe_call(engine._autonomous_scrapy_research) or "[Scrapy research failed]"
            return "[Scrapy research not available — niblit_agents.ScrapyResearchAgent not wired]"

        if action.startswith("scrapy-search "):
            query = action.replace("scrapy-search", "").strip()
            if not query:
                return "Usage: autonomous-learn scrapy-search <query>"
            agent = engine._get_scrapy_agent() if hasattr(engine, "_get_scrapy_agent") else None
            if not agent:
                return "[Scrapy agent unavailable — Scrapy not installed]"
            try:
                results = agent.search_web(query)
                valid = [r for r in (results or []) if isinstance(r, dict) and "error" not in r]
                if not valid:
                    return f"No Scrapy results for: {query}"
                lines = [f"  [{i+1}] {r.get('title','(no title)')} — {r.get('snippet','')[:120]}"
                         for i, r in enumerate(valid[:5])]
                return f"🕷️ Scrapy results for {query!r}:\n" + "\n".join(lines)
            except Exception as exc:
                return f"[Scrapy search error: {exc}]"

        return (
            "Usage:\n"
            "autonomous-learn start              — Start autonomous learning (incl. code loop)\n"
            "autonomous-learn stop               — Stop autonomous learning\n"
            "autonomous-learn status             — View full learning statistics\n"
            "autonomous-learn code-status        — View programming literacy status\n"
            "autonomous-learn self-learn         — Run structural self-learn sequence now\n"
            "autonomous-learn evolve-sequence    — Run structured evolve sequence now\n"
            "autonomous-learn command-awareness  — Study all registered commands\n"
            "autonomous-learn command-exec       — Execute safe diagnostic commands\n"
            "autonomous-learn topic-seed         — Derive & seed new topics to ALE + SLSA + KB queue\n"
            "autonomous-learn serpex-research    — Run ALE Step 27 (Serpex validated research) now\n"
            "autonomous-learn serpex-search <q>  — Live Serpex web search for <q> with relevance filter\n"
            "autonomous-learn scrapy-research    — Run ScrapyResearch step now\n"
            "autonomous-learn scrapy-search <q>  — Live DuckDuckGo search via ScrapyResearchAgent\n"
            "autonomous-learn add-topic <topic>  — Add research topic\n"
            "autonomous-learn add-topics <t1,t2> — Add multiple topics"
        )

    # ─────────────────────────────────
    # AUTO-RESEARCH CONTROL
    # ─────────────────────────────────
    def _handle_auto_research(self, cmd):
        """Start one governed local evidence cycle, stop owned work, or inspect status.

        Start/on/resume share the canonical ALE task authority. They do not
        enable independent research loops, paid calls or weight training.
        """
        if not self.core:
            return "[Core not available]"

        lower = cmd.strip().lower()
        action = lower.replace("auto-research", "").strip()

        researcher = getattr(self.core, "researcher", None) or getattr(self.core, "self_researcher", None)
        engine = getattr(self.core, "autonomous_engine", None)

        if action in ("start", "on", "resume"):
            return self.core._cmd_autonomous_start("")

        if action in ("stop", "off", "pause"):
            return self.core._cmd_autonomous_stop("")

        if action in ("status", ""):
            parts = []
            if researcher and hasattr(researcher, "auto_research_status"):
                parts.append(safe_call(researcher.auto_research_status) or "SelfResearcher: unknown")
            if engine:
                ale_state = "running ✅" if engine.running else "stopped ⏹️"
                topic = (engine.get_current_topic() if hasattr(engine, "get_current_topic")
                         else None) or "not started"
                ingest_wait = (engine.get_research_ingest_wait()
                               if hasattr(engine, "get_research_ingest_wait") else "?")
                parts.append(
                    f"ALE: {ale_state} | "
                    f"Cycle: #{engine._cycle_count} | "
                    f"Current topic: {topic!r} | "
                    f"Ingest wait: {ingest_wait}s"
                )
            else:
                parts.append("ALE: not initialized")
            return "\n".join(parts) if parts else "[Auto-research: status unavailable]"

        return (
            "Usage:\n"
            "  auto-research start   — Start one bounded local evidence cycle\n"
            "  auto-research stop    — Request stop of the owned ALE worker\n"
            "  auto-research status  — Show auto-research and ALE state\n"
            "  auto-research pause   — Alias for stop\n"
            "  auto-research resume  — Alias for start"
        )

    def _handle_trading(self, cmd: str) -> str:
        """Handle autonomous trading-brain commands.

        Commands::

            trading start              — Launch the autonomous trading cycle
            trading stop               — Stop the autonomous trading cycle
            trading status             — Show trading brain state
            trading cycle              — Run a single observe→decide cycle now
            trading pair <SYMBOL>      — Switch to a different trading pair
            trading pair <SYMBOL> <IV> — Switch pair and kline interval (e.g. 5m)

        The trading brain fetches live Binance market data every
        ``TRADING_CYCLE_SECS`` seconds (default 60), computes RSI/MACD/EMA
        indicators, embeds the market state into fused memory (SQLite +
        Qdrant), retrieves similar past states, and produces a BUY / SELL /
        HOLD signal.
        """
        if not self.core:
            return "[Core not available]"

        brain = getattr(self.core, "trading_brain", None)
        if brain is None:
            return (
                "⚠️  TradingBrain is not initialised.\n"
                "   Check that python-binance, pandas, ta, and numpy are installed:\n"
                "   pip install python-binance pandas ta numpy"
            )

        lower = cmd.strip().lower()
        action = lower.replace("trading", "").strip()

        if action in ("start", "on"):
            if brain.running:
                return f"ℹ️  Trading cycle already running (symbol={brain.symbol}, cycle={brain.cycle_secs}s)"
            ok = brain.start()
            if ok:
                return (
                    f"🚀 Trading Brain autonomous cycle started ✅\n"
                    f"   Symbol: {brain.symbol}  |  Interval: {brain.interval}  "
                    f"|  Cycle: every {brain.cycle_secs}s\n"
                    f"   Type 'trading status' to monitor or 'trading stop' to halt."
                )
            return "ℹ️  Could not start trading cycle (already running?)"

        if action in ("stop", "off"):
            if not brain.running:
                return "ℹ️  Trading cycle is not currently running."
            ok = brain.stop()
            if ok:
                return "⏹️  Trading Brain autonomous cycle stopped ✅"
            return "ℹ️  Trading cycle was not running."

        if action in ("status", ""):
            st = brain.status()
            state_icon = "✅ running" if st["running"] else "⏹️ stopped"
            return (
                f"[Trading Brain Status]\n"
                f"  State:         {state_icon}\n"
                f"  Symbol:        {st['symbol']}\n"
                f"  Interval:      {st['interval']}\n"
                f"  Cycle every:   {st['cycle_secs']}s\n"
                f"  Cycles run:    {st['cycle_count']}\n"
                f"  Last decision: {st['last_decision']}\n"
                f"  Last cycle:    {st['last_cycle_ts']}\n"
                f"  Binance:       {'✅' if st['binance_available'] else '❌ unavailable'}\n"
                f"  Memory:        {'✅' if st['memory_available'] else '❌ unavailable'}"
            )

        if action in ("cycle", "run", "once"):
            decision = safe_call(brain.cycle) or "HOLD"
            return f"🔄 Single trading cycle complete → Decision: **{decision}**"

        if action.startswith("pair") or action.startswith("switch"):
            # trading pair ETHUSDT [5m]  OR  trading switch ETHUSDT [5m]
            rest = action.replace("pair", "").replace("switch", "").strip()
            parts = rest.split()
            if not parts:
                return (
                    f"ℹ️  Current trading pair: {brain.symbol} / {brain.interval}\n"
                    "   Usage: trading pair <SYMBOL> [INTERVAL]\n"
                    "   e.g.:  trading pair ETHUSDT\n"
                    "          trading pair SOLUSDT 5m"
                )
            new_symbol = parts[0].upper()
            new_interval = parts[1] if len(parts) > 1 else None
            result = safe_call(brain.switch_pair, new_symbol, new_interval) or {}
            sym = result.get("symbol", new_symbol)
            ivl = result.get("interval", brain.interval)
            restarted = result.get("restarted", False)
            restart_note = " (autonomous cycle restarted automatically)" if restarted else ""
            msg = (
                f"🔀 Trading pair switched ✅\n"
                f"   Symbol:   {sym}\n"
                f"   Interval: {ivl}"
            )
            if restart_note:
                msg += f"\n  {restart_note}"
            return msg

        if action.startswith("learn") or action.startswith("patterns") or action.startswith("analyze"):
            pair_filter = ""
            parts = action.split(None, 1)
            if len(parts) > 1:
                pair_filter = parts[1].strip().upper()
            try:
                from modules.trade_kb_learner import TradeKBLearner
                kb = getattr(self.core, "db", None)
                learner = TradeKBLearner(knowledge_db=kb)
                return learner.summarize(pair=pair_filter or None)
            except Exception as exc:
                return f"[Trading patterns] error: {exc}"

        return (
            "Usage:\n"
            "  trading start              — Start autonomous trading cycle\n"
            "  trading stop               — Stop autonomous trading cycle\n"
            "  trading status             — Show trading brain state\n"
            "  trading cycle              — Run a single cycle now (manual trigger)\n"
            "  trading pair <SYMBOL>      — Switch to a different trading pair (e.g. ETHUSDT)\n"
            "  trading pair <SYMBOL> <IV> — Switch pair and interval  (e.g. SOLUSDT 5m)\n"
            "  trading patterns [PAIR]    — Show learned trading patterns from KB history\n"
            "  trading learn              — Alias for 'trading patterns'"
        )

    # ─────────────────────────────────
    # BUILDS INTEGRATION
    # ─────────────────────────────────
    def _handle_builds_integration(self, cmd: str) -> str:
        """Handle builds/python script integration commands.

        Commands::

            builds status           — Show which builds/python scripts are loaded + usage stats
            builds list             — List all .py files in the builds/python directory
            builds run              — Run all loaded builds scripts and display their output
            builds nlp <text>       — Process <text> through the NLP processor (keywords, bigrams)
            builds inspect <path>   — Inspect a binary file (format, size, hex preview)

        The builds/python scripts are auto-generated by Niblit's ALE code-generation
        pipeline.  The BuildsIntegrator wraps them so the NLP, data-structure,
        binary-parsing, and chat-completion capabilities they contain can be used
        by the autonomous learning cycle (steps 21, 22, 23, 29) and interactively
        via this command.
        """
        if not self.core:
            return "[Core not available]"

        bi = getattr(self.core, "builds_integrator", None)
        if bi is None:
            return (
                "⚠️  BuildsIntegrator is not initialised.\n"
                "   Check that modules/builds_integrator.py exists and that the\n"
                "   builds/python/ directory is present."
            )

        lower = cmd.strip().lower()
        action = lower.replace("builds", "").strip()

        # ── status ───────────────────────────────────────────────────────────
        if action in ("status", "") or not action:
            st = bi.status()
            lines = [
                "[Builds Integration Status]",
                f"  NLP processor:        {'✅' if st['nlp_available'] else '❌ unavailable'}",
                f"  Data structures:      {'✅' if st['data_struct_available'] else '❌ unavailable'}",
                f"  Binary parser:        {'✅' if st['binary_available'] else '❌ unavailable'}",
                f"  Chat-completion:      {'✅' if st['chat_available'] else '❌ unavailable'}",
                f"  Data processor:       {'✅' if st['data_proc_available'] else '❌ unavailable'}",
                f"  NLP calls:            {st['nlp_calls']}",
                f"  Binary inspections:   {st['binary_calls']}",
                f"  JSONL loads:          {st['jsonl_loads']}",
                f"  Chat sessions:        {st['chat_sessions']}",
                f"  Builds dir:           {st['builds_dir']}",
                f"  Builds dir exists:    {'✅' if st['builds_dir_exists'] else '❌'}",
            ]
            return "\n".join(lines)

        # ── list ─────────────────────────────────────────────────────────────
        if action == "list":
            scripts = bi.list_builds()
            if not scripts:
                return "ℹ️  No scripts found in builds/python/"
            lines = ["📦 builds/python/ scripts:"]
            for s in scripts:
                desc = f" — {s['description']}" if s.get("description") else ""
                lines.append(f"  {s['name']}{desc}")
            return "\n".join(lines)

        # ── run ──────────────────────────────────────────────────────────────
        if action == "run":
            results = bi.run_all()
            if not results:
                return "ℹ️  No builds scripts available to run."
            lines = ["🔄 Builds scripts executed:"]
            for name, data in results.items():
                lines.append(f"  [{name}] {data}")
            return "\n".join(lines)

        # ── nlp ──────────────────────────────────────────────────────────────
        if action.startswith("nlp"):
            text = cmd.strip()[len("builds"):].strip()[len("nlp"):].strip()
            if not text:
                return "Usage: builds nlp <text to process>"
            result = bi.nlp_process(text)
            if not result:
                return "ℹ️  NLP processor unavailable or text too short."
            lines = [
                "🔤 NLP Analysis:",
                f"  Keywords:    {', '.join(result.get('keywords', [])[:10]) or '—'}",
                f"  Bigrams:     {', '.join(result.get('bigrams', [])[:8]) or '—'}",
                f"  Token count: {result.get('token_count', 0)}",
            ]
            return "\n".join(lines)

        # ── inspect ──────────────────────────────────────────────────────────
        if action.startswith("inspect"):
            path = cmd.strip()[len("builds"):].strip()[len("inspect"):].strip()
            if not path:
                return "Usage: builds inspect <file-path>"
            result = bi.inspect_binary(path)
            if "error" in result:
                return f"❌ Inspect failed: {result['error']}"
            lines = [
                "🔍 Binary Inspection:",
                f"  Path:    {result.get('path', path)}",
                f"  Format:  {result.get('format', 'unknown')}",
                f"  Size:    {result.get('size', 0):,} bytes",
            ]
            hexdump = result.get("hexdump", "")
            if hexdump:
                # Show first 8 lines of hexdump
                dump_lines = hexdump.splitlines()[:8]
                lines.append("  Hexdump (first 128 bytes):")
                for dl in dump_lines:
                    lines.append(f"    {dl}")
            return "\n".join(lines)

        return (
            "Usage:\n"
            "  builds status           — Show builds script integration status\n"
            "  builds list             — List all builds/python scripts\n"
            "  builds run              — Run all builds scripts\n"
            "  builds nlp <text>       — NLP-process text (keywords, bigrams)\n"
            "  builds inspect <path>   — Inspect a binary file"
        )

    # ─────────────────────────────────
    # REALTIME STREAM
    # ─────────────────────────────────
    def _handle_refresh_topics(self, cmd: str) -> str:
        """Trigger an on-demand dynamic topic refresh via DynamicTopicManager.

        Commands::

            refresh-topics           — propose and inject new topics now
            refresh-topics status    — show current topic list size + DTM state
            refresh-topics add <t>   — add a seed topic to DynamicTopicManager
        """
        lower = cmd.strip().lower()
        action = lower.replace("refresh-topics", "").replace("refresh topics", "").strip()

        dtm = getattr(self.core, "dynamic_topic_manager", None) if self.core else None
        ale = getattr(self.core, "autonomous_engine", None) if self.core else None

        if action in ("", "now", "run", "refresh"):
            if dtm is None:
                return "[DynamicTopicManager] not available — ensure niblit_core init succeeded"
            try:
                new_topics = dtm.propose_new_topics(batch_size=10)
                if not new_topics:
                    return "ℹ️ No new topics proposed (all candidates already researched)"
                injected = 0
                if ale is not None:
                    if hasattr(ale, "update_research_topics"):
                        ale.update_research_topics(new_topics)
                        injected = len(new_topics)
                    elif hasattr(ale, "add_research_topics"):
                        added = ale.add_research_topics(new_topics)
                        injected = len(added)
                lines = [f"✅ Dynamic topic refresh complete — {len(new_topics)} new topics proposed"]
                if injected:
                    lines.append(f"   🤖 Injected {injected} topics into ALE")
                lines.append("   Topics: " + ", ".join(new_topics[:5]) +
                             ("…" if len(new_topics) > 5 else ""))
                return "\n".join(lines)
            except Exception as exc:
                return f"[refresh-topics] Error: {exc}"

        if action in ("status", "info"):
            parts = []
            if dtm:
                parts.append(f"DynamicTopicManager: ready ✅")
                parts.append(f"  Seeds: {len(dtm.seed_topics)} topics")
                parts.append(f"  Enrichment sources: {len(dtm.enrichment_sources)}")
                parts.append(f"  Embedding model: {dtm.embedding_model}")
                parts.append(f"  VectorStore: {'wired ✅' if dtm.vector_store else 'not wired'}")
            else:
                parts.append("DynamicTopicManager: not available ❌")
            if ale and hasattr(ale, "research_topics"):
                parts.append(f"ALE research_topics: {len(ale.research_topics)} active topics")
            thread = getattr(self.core, "_topic_refresh_thread", None) if self.core else None
            if thread:
                parts.append(f"BackgroundTopicRefresh thread: {'alive ✅' if thread.is_alive() else 'stopped ⏹️'}")
            return "\n".join(parts) if parts else "[refresh-topics status unavailable]"

        if action.startswith("add "):
            seed = cmd.strip()[cmd.strip().lower().find("add ") + 4:].strip()
            if not seed:
                return "Usage: refresh-topics add <topic>"
            if dtm:
                dtm.add_seed(seed)
                return f"✅ Added seed topic: {seed!r}"
            return "[DynamicTopicManager not available]"

        return (
            "Usage:\n"
            "  refresh-topics           — Propose and inject fresh research topics now\n"
            "  refresh-topics status    — Show DynamicTopicManager and ALE topic-list state\n"
            "  refresh-topics add <t>   — Add a seed topic to the DynamicTopicManager"
        )

    # ─────────────────────────────────
    # PARAMETER MANAGER RELOAD (additive)
    # ─────────────────────────────────
    def _handle_reload_params(self) -> str:
        """Trigger an on-demand reload of ParameterManager.

        Reloads parameters from the local JSON file and optional remote URL,
        then pushes a notification to the notification queue with the summary
        of what changed.

        Command::

            reload_params   — Reload parameters from file + remote
        """
        # Try niblit_core first
        if self.core and hasattr(self.core, "_cmd_reload_params"):
            return safe_call(self.core._cmd_reload_params)

        # Fall back to the module-level singleton directly
        try:
            from modules.parameter_manager import parameter_manager
            return parameter_manager.reload()
        except Exception as exc:
            return f"[reload_params] Error: {exc}"

    # ─────────────────────────────────
    # EXPLICIT SELF-HEAL TRIGGER (additive)
    # ─────────────────────────────────
    def _handle_run_selfheal(self) -> str:
        """Trigger a self-heal / self-repair cycle explicitly.

        Runs the SelfHealer (or equivalent) and pushes a notification with the
        results.  All work is synchronous (user explicitly requested it) but
        a daemon thread can be used for long-running cycles.

        Command::

            run_selfheal   — Run SelfHealer cycle and return findings
        """
        # Try niblit_core first
        if self.core and hasattr(self.core, "_cmd_run_selfheal"):
            return safe_call(self.core._cmd_run_selfheal)

        # Try self_healer directly
        if self.core and getattr(self.core, "self_healer", None):
            healer = self.core.self_healer
            result = None
            for method in ("run_cycle", "repair", "full_heal", "run"):
                if hasattr(healer, method):
                    try:
                        fn = getattr(healer, method)
                        result = fn(self.core) if method == "full_heal" else fn()
                    except Exception as exc:
                        result = f"[SelfHealer.{method} error] {exc}"
                    break
            return result or "✅ Self-heal cycle completed (no output returned)"

        return "[run_selfheal] SelfHealer not available"

    # ── LEAN CLI handler (additive) ───────────────────────────────────────────

    def _handle_lean(self, cmd: str) -> str:
        """Route 'lean ...' commands to the LeanEngine / LeanDeployEngine / LeanAlgoManager.

        Strips the leading 'lean' token and delegates to core._cmd_lean()
        or core._cmd_lean_deploy() for 'lean deploy ...' sub-commands.
        Falls back gracefully if core or LeanEngine is unavailable.
        """
        # Strip leading 'lean' token
        stripped = cmd.strip()
        if stripped.lower().startswith("lean"):
            stripped = stripped[4:].lstrip()

        # Route 'lean algo ...' to LeanAlgoManager
        if stripped.lower().startswith("algo"):
            algo_cmd = stripped[4:].lstrip()
            return self._handle_lean_algo(algo_cmd)

        # Route 'lean deploy ...' to LeanDeployEngine
        if stripped.lower().startswith("deploy"):
            deploy_cmd = stripped[6:].lstrip()
            if self.core and hasattr(self.core, "_cmd_lean_deploy"):
                return safe_call(lambda: self.core._cmd_lean_deploy(deploy_cmd))
            try:
                from modules.lean_deploy_engine import get_lean_deploy_engine as _glde
                return _glde().status()
            except Exception as exc:
                return f"[lean deploy] LeanDeployEngine not available: {exc}"

        # Delegate to core's _cmd_lean
        if self.core and hasattr(self.core, "_cmd_lean"):
            return safe_call(lambda: self.core._cmd_lean(stripped))

        # Direct LeanEngine fallback (no core)
        try:
            from modules.lean_engine import get_lean_engine as _gle
            engine = _gle()
            return engine.status() if not stripped else "[lean] Core not available — limited LEAN support"
        except Exception as exc:
            return f"[lean] LeanEngine not available: {exc}"

    def _handle_lean_algo(self, cmd: str) -> str:
        """Route 'lean algo <sub>' to LeanAlgoManager.

        Subcommands
        -----------
        status                    — Show LeanAlgoManager status
        signal                    — Show current Niblit signal
        deploy-all [dry-run]      — Deploy all algorithms to QC Cloud
        projects                  — List deployed project IDs
        start <project_id>        — Start live practice on paper brokerage
        stop  <project_id>        — Stop a live algorithm
        results                   — Show latest AI Master performance
        help                      — Show this help
        """
        # Get or create manager
        mgr = getattr(self.core, "lean_algo_manager", None)
        if mgr is None:
            try:
                from modules.lean_algo_manager import get_lean_algo_manager as _glam
                lean_deploy = getattr(self.core, "lean_deploy_engine", None)
                trading_brain = getattr(self.core, "trading_brain", None)
                knowledge_db = getattr(self.core, "db", None) or getattr(self.core, "memory", None)
                mgr = _glam(
                    trading_brain=trading_brain,
                    lean_deploy_engine=lean_deploy,
                    knowledge_db=knowledge_db,
                )
                if self.core:
                    self.core.lean_algo_manager = mgr
            except Exception as exc:
                return f"[lean algo] LeanAlgoManager not available: {exc}"

        sub = cmd.strip().lower()

        if not sub or sub == "status":
            return mgr.status()

        if sub == "signal":
            return mgr.show_signal()

        if sub.startswith("deploy-all"):
            dry = "dry" in sub or "dry-run" in sub
            return mgr.deploy_all(dry_run=dry)

        if sub == "projects":
            return mgr.list_projects()

        if sub.startswith("start"):
            parts = sub.split()
            if len(parts) < 2:
                return "Usage: lean algo start <project_id> [brokerage]"
            try:
                pid = int(parts[1])
            except ValueError:
                return f"Invalid project_id: {parts[1]}"
            brokerage = parts[2] if len(parts) > 2 else "PaperBrokerage"
            return mgr.start_live(pid, brokerage)

        if sub.startswith("stop"):
            parts = sub.split()
            if len(parts) < 2:
                return "Usage: lean algo stop <project_id>"
            lean_deploy = getattr(self.core, "lean_deploy_engine", None)
            if not lean_deploy:
                return "[lean algo stop] LeanDeployEngine not available"
            try:
                pid = int(parts[1])
                r = lean_deploy._api("POST", "live/stop", {"projectId": pid})
                if "error" in r:
                    return f"[lean algo stop] {r['error']}"
                return f"✅ Live algorithm stopped for project {pid}"
            except Exception as exc:
                return f"[lean algo stop] Failed: {exc}"

        if sub == "results":
            return mgr.show_results()

        if sub == "help":
            return (
                "lean algo commands:\n"
                "  lean algo status            — Show manager status\n"
                "  lean algo signal            — Show current Niblit AI signal\n"
                "  lean algo deploy-all        — Deploy all 20 algorithms to QC Cloud\n"
                "  lean algo deploy-all dry-run— Preview deployment (no changes)\n"
                "  lean algo projects          — List deployed project IDs\n"
                "  lean algo start <id>        — Start live practice (paper brokerage)\n"
                "  lean algo stop  <id>        — Stop live algorithm\n"
                "  lean algo results           — Latest Niblit AI Master performance\n"
                "  lean algo help              — Show this help"
            )

        return f"Unknown lean algo subcommand '{cmd}'. Type 'lean algo help'."

    # ── Market data handler (additive) ────────────────────────────────────────

    def _handle_market_data(self, cmd: str) -> str:
        """Route 'market ...' commands to MarketDataProviders.

        Sub-commands: status, overview, fetch, multi, info, oanda-*, ccxt-*, alpaca-*.
        """
        stripped = cmd.strip()
        for prefix in ("market data", "market"):
            if stripped.lower().startswith(prefix):
                stripped = stripped[len(prefix):].lstrip()
                break

        if self.core and hasattr(self.core, "_cmd_market_data"):
            return safe_call(lambda: self.core._cmd_market_data(stripped))

        try:
            from modules.market_data_providers import get_market_data_providers as _gmdp
            return _gmdp().status()
        except Exception as exc:
            return f"[market] MarketDataProviders not available: {exc}"

    # ── Trading study handler (additive) ──────────────────────────────────────

    def _handle_trading_study(self, cmd: str) -> str:
        """Route 'trading study ...' commands to TradingStudy.

        Sub-commands: status, brain, market, lean, live, deep, journal, meta,
                      auto-start, auto-stop, log.
        """
        stripped = cmd.strip()
        for prefix in ("trading study", ):
            if stripped.lower().startswith(prefix):
                stripped = stripped[len(prefix):].lstrip()
                break

        if self.core and hasattr(self.core, "_cmd_trading_study"):
            return safe_call(lambda: self.core._cmd_trading_study(stripped))

        try:
            from modules.trading_study import get_trading_study as _gts
            return _gts().status()
        except Exception as exc:
            return f"[trading study] TradingStudy not available: {exc}"

    # ── Hardware scanner handler (additive) ───────────────────────────────────

    def _handle_hardware(self, cmd: str) -> str:
        """Route 'hardware ...' commands to HardwareScanner."""
        if self.core and hasattr(self.core, "_cmd_hardware"):
            return safe_call(lambda: self.core._cmd_hardware(cmd))
        try:
            from modules.hardware_scanner import get_hardware_scanner as _ghs
            return _ghs().summary()
        except Exception as exc:
            return f"[hardware] HardwareScanner not available: {exc}"

    # ── OS integration handler (additive) ─────────────────────────────────────

    def _handle_os(self, cmd: str) -> str:
        """Route 'os ...' / 'platform ...' commands to OSIntegration."""
        if self.core and hasattr(self.core, "_cmd_os"):
            return safe_call(lambda: self.core._cmd_os(cmd))
        try:
            from modules.os_integration import get_os_integration as _goi
            return _goi().info()
        except Exception as exc:
            return f"[os] OSIntegration not available: {exc}"

    # ── BIOS integration handler (additive) ──────────────────────────────────

    def _handle_bios(self, cmd: str) -> str:
        """Route 'bios ...' commands to BIOSIntegration."""
        if self.core and hasattr(self.core, "_cmd_bios"):
            return safe_call(lambda: self.core._cmd_bios(cmd))
        try:
            from modules.bios_integration import get_bios_integration as _gbi
            return _gbi().summary()
        except Exception as exc:
            return f"[bios] BIOSIntegration not available: {exc}"

    # ── Kernel integration handler (additive) ────────────────────────────────

    def _handle_krnl(self, cmd: str) -> str:
        """Route 'krnl ...' / 'kernel ...' commands to KernelIntegration."""
        if self.core and hasattr(self.core, "_cmd_krnl"):
            return safe_call(lambda: self.core._cmd_krnl(cmd))
        try:
            from modules.kernel_integration import get_kernel_integration as _gki
            return _gki().summary()
        except Exception as exc:
            return f"[krnl] KernelIntegration not available: {exc}"

    # ── Device control handler (additive) ────────────────────────────────────

    def _handle_device_ctrl(self, cmd: str) -> str:
        """Route 'cmd exec ...' / 'ctrl ...' commands to DeviceControl."""
        if self.core and hasattr(self.core, "_cmd_device_ctrl"):
            return safe_call(lambda: self.core._cmd_device_ctrl(cmd))
        try:
            from modules.device_control import get_device_control as _gdc
            return _gdc().status()
        except Exception as exc:
            return f"[device ctrl] DeviceControl not available: {exc}"

    # ── Device mesh handler (additive) ───────────────────────────────────────

    def _handle_mesh(self, cmd: str) -> str:
        """Route 'mesh ...' commands to DeviceMesh."""
        if self.core and hasattr(self.core, "_cmd_mesh"):
            return safe_call(lambda: self.core._cmd_mesh(cmd))
        try:
            from modules.device_mesh import get_device_mesh as _gdm
            return _gdm().summary()
        except Exception as exc:
            return f"[mesh] DeviceMesh not available: {exc}"

    # ── GitHub deep research handler (additive) ───────────────────────────────

    def _handle_github_deep(self, cmd: str) -> str:
        """Route 'github-deep ...' commands to GitHubDeepResearch."""
        if self.core and hasattr(self.core, "_cmd_github_deep"):
            return safe_call(lambda: self.core._cmd_github_deep(cmd))
        try:
            from modules.github_deep_research import get_github_deep_research as _ggh
            return _ggh().status()
        except Exception as exc:
            return f"[github-deep] GitHubDeepResearch not available: {exc}"

    # ── SecurityMembrane handler (additive) ───────────────────────────────────

    def _handle_security(self, cmd: str) -> str:
        """Route 'security ...' / 'sec-membrane ...' commands."""
        lower = cmd.strip().lower()
        # Strip prefix
        for prefix in ("sec-membrane", "security"):
            if lower.startswith(prefix):
                sub = lower[len(prefix):].strip()
                break
        else:
            sub = lower

        try:
            from modules.security_membrane import get_security_membrane as _gsm
            membrane = _gsm(knowledge_db=getattr(self.core, "db", None) if self.core else None)
            if sub in ("", "status"):
                import json as _json
                return _json.dumps(membrane.status(), indent=2, default=str)
            if sub.startswith("events"):
                import json as _json
                return _json.dumps(membrane.get_events(50), indent=2, default=str)
            return (
                "Security membrane commands:\n"
                "  security status   — rate-limit stats & recent events\n"
                "  security events   — last 50 security events"
            )
        except Exception as exc:
            return f"[security] SecurityMembrane not available: {exc}"

    # ── CyberMembrane handler (advanced adaptive security) ───────────────────

    def _handle_cyber_membrane(self, cmd: str) -> str:
        """Route 'cyber ...' / 'membrane ...' commands to the advanced CyberMembrane."""
        lower = cmd.strip().lower()
        for prefix in ("cyber-membrane", "cybermembrane", "cyber", "membrane"):
            if lower.startswith(prefix):
                sub = lower[len(prefix):].strip()
                break
        else:
            sub = lower

        try:
            from modules.niblit_cyber_membrane import get_cyber_membrane as _gcm
            mem = _gcm(knowledge_db=getattr(self.core, "db", None) if self.core else None)
            import json as _json
            if sub in ("", "status"):
                status = mem.status()
                try:
                    from modules.port_security_gate import get_port_security_gate as _gpg
                    status["port_security"] = _gpg().status()
                except Exception as exc:
                    status["port_security"] = {"error": type(exc).__name__}
                return _json.dumps(status, indent=2, default=str)
            if sub.startswith("ports"):
                from modules.port_security_gate import get_port_security_gate as _gpg
                return _json.dumps(_gpg().status(), indent=2, default=str)
            if sub.startswith("release"):
                _parts = sub.split()
                if len(_parts) < 2:
                    return "Usage: cyber release <client-ip>"
                from modules.port_security_gate import get_port_security_gate as _gpg
                _ip = _parts[1]
                return ("Released " + _ip) if _gpg().release(_ip) else ("No hold for " + _ip)
            if sub.startswith("threats"):
                return _json.dumps(mem.get_threat_log(50), indent=2, default=str)
            if sub.startswith("firewall"):
                return _json.dumps(mem.adaptive_firewall.global_stats(), indent=2, default=str)
            if sub.startswith("tracker"):
                findings = mem.tracker_sensor.scan()
                return _json.dumps(findings or [{"status": "No active trackers detected"}],
                                   indent=2, default=str)
            if sub.startswith("integrity"):
                violations = mem.integrity_monitor.check()
                return _json.dumps(
                    violations or [{"status": "All module files intact"}],
                    indent=2, default=str,
                )
            if sub.startswith("rebaseline"):
                # Operator-only: accept the current modules/ files as the new
                # integrity baseline after a reviewed change.
                import shlex
                parts = shlex.split(sub)
                if len(parts) < 2 or parts[1].strip().lower() not in {"confirm", "operator", "apply"}:
                    return "Usage: cyber rebaseline confirm  (operator-only; accepts current module files)"
                count = mem.integrity_monitor.baseline()
                return _json.dumps({
                    "status": "rebased",
                    "files": count,
                    "detail": "Integrity baseline updated from current modules/ files.",
                }, indent=2)
            return (
                "Cyber membrane commands:\n"
                "  cyber status     — overall membrane health\n"
                "  cyber threats    — last 50 threat events\n"
                "  cyber firewall   — adaptive firewall statistics\n"
                "  cyber tracker    — run tracker / spy process scan now\n"
                "  cyber integrity  — run file-integrity check now\n"
                "  cyber rebaseline confirm — operator-only integrity baseline reset"
            )
        except Exception as exc:
            return f"[cyber] CyberMembrane not available: {exc}"

    # ── DefensiveEvolutionLoop handler (additive) ────────────────────────────

    def _handle_evolution(self, cmd: str) -> str:
        """Route 'evolution ...' / 'evo ...' commands to the DefensiveEvolutionLoop."""
        lower = cmd.strip().lower()
        for prefix in ("evolution", "evo"):
            if lower.startswith(prefix):
                sub = lower[len(prefix):].strip()
                break
        else:
            sub = lower

        try:
            from modules.niblit_defensive_evolution_loop import get_evolution_loop as _gel
            loop = _gel()
            import json as _json
            if loop is None:
                return (
                    "[evolution] Evolution loop not initialised yet. "
                    "It starts automatically when CyberMembrane is active."
                )
            if sub in ("", "status"):
                return _json.dumps(loop.stats(), indent=2, default=str)
            if sub.startswith("bypasses"):
                return _json.dumps(
                    list(loop._bypass_discoveries)[-20:], indent=2, default=str
                )
            if sub.startswith("cycle"):
                summary = loop.evolution_cycle()
                return _json.dumps(summary, indent=2, default=str)
            if sub.startswith("stop"):
                loop.stop()
                return "[evolution] Evolution loop stopped."
            if sub.startswith("start"):
                loop.start()
                return "[evolution] Evolution loop started."
            return (
                "Evolution loop commands:\n"
                "  evolution status   — stats: cycles, bypasses, queue, CPU load\n"
                "  evolution bypasses — last 20 bypass discoveries\n"
                "  evolution cycle    — trigger one evolution cycle now\n"
                "  evolution start    — start background thread\n"
                "  evolution stop     — stop background thread"
            )
        except Exception as exc:
            return f"[evolution] DefensiveEvolutionLoop not available: {exc}"

    # ── Cognitive Graph Kernel v1.0 handler (additive) ───────────────────────

    def _handle_cognitive_graph_kernel(self, cmd: str) -> str:
        """Route 'cgk ...' / 'cognitive-graph ...' commands to the CognitiveGraphKernel."""
        lower = cmd.strip().lower()
        for prefix in ("cognitive-graph", "cognitivegraph", "cgk"):
            if lower.startswith(prefix):
                sub = lower[len(prefix):].strip()
                break
        else:
            sub = lower

        try:
            from modules.niblit_cognitive_graph_kernel import get_cognitive_graph_kernel
            kernel = get_cognitive_graph_kernel(
                knowledge_db=getattr(self.core, "db", None) if self.core else None,
            )
            import json as _json

            if sub in ("", "status"):
                return _json.dumps(kernel.status(), indent=2, default=str)

            if sub.startswith("graph"):
                return _json.dumps(kernel.graph.stats(), indent=2, default=str)

            if sub.startswith("events"):
                return _json.dumps(kernel.bus.stats(), indent=2, default=str)

            if sub.startswith("memory"):
                return _json.dumps(kernel.memory.stats(), indent=2, default=str)

            if sub.startswith("membrane"):
                return _json.dumps({
                    "stats": kernel.membrane.stats(),
                    "recent_threats": kernel.membrane.get_threat_log(20),
                }, indent=2, default=str)

            if sub.startswith("evolution"):
                return _json.dumps(kernel.evolution.stats(), indent=2, default=str)

            if sub.startswith("tick"):
                n = 1
                parts = sub.split()
                if len(parts) > 1 and parts[1].isdigit():
                    n = min(int(parts[1]), 100)
                total = sum(kernel.tick() for _ in range(n))
                return f"[cgk] Ran {n} tick(s) — {total} events processed."

            if sub.startswith("start"):
                kernel.start()
                return "[cgk] CognitiveGraphKernel started."

            if sub.startswith("stop"):
                kernel.stop()
                return "[cgk] CognitiveGraphKernel stopped."

            return (
                "Cognitive Graph Kernel commands:\n"
                "  cgk status      — full kernel status\n"
                "  cgk graph       — knowledge graph stats\n"
                "  cgk events      — event bus stats\n"
                "  cgk memory      — memory layer stats\n"
                "  cgk membrane    — security membrane stats + threat log\n"
                "  cgk evolution   — evolution graph runtime stats\n"
                "  cgk tick [N]    — run N deterministic tick cycles (default 1)\n"
                "  cgk start       — start background tick + evolution loops\n"
                "  cgk stop        — stop background loops"
            )
        except Exception as exc:
            return f"[cgk] CognitiveGraphKernel not available: {exc}"

    # ── Fortress Cycle handler (additive) ────────────────────────────────────

    def _handle_fortress(self, cmd: str) -> str:
        """Route 'fortress ...' commands to the FortressCycle / CognitiveGraphKernel."""
        import json as _json
        lower = cmd.strip().lower()
        sub = lower[len("fortress"):].strip() if lower.startswith("fortress") else lower

        try:
            from modules.niblit_cognitive_graph_kernel import get_cognitive_graph_kernel
            kernel = get_cognitive_graph_kernel(
                knowledge_db=getattr(self.core, "db", None) if self.core else None,
            )

            if sub in ("", "status"):
                from modules.universe_registry import get_universe_registry
                from modules.evolution_queue import get_evolution_queue
                data = {
                    "kernel": kernel.status(),
                    "universes": get_universe_registry().stats(),
                    "evolution_queue": get_evolution_queue().stats(),
                }
                return _json.dumps(data, indent=2, default=str)

            if sub == "tick":
                if self.core is not None:
                    summary = self.core.fortress_tick()
                else:
                    summary = kernel.fortress_cycle()
                return _json.dumps(summary, indent=2, default=str)

            if sub.startswith("run"):
                parts = sub.split()
                n = 3
                if len(parts) > 1 and parts[1].isdigit():
                    n = min(int(parts[1]), 20)
                results = []
                for _ in range(n):
                    s = kernel.fortress_cycle()
                    results.append({"cycle_id": s.get("cycle_id", "")[:8],
                                    "universes": len(s.get("universes_touched", [])),
                                    "incidents": len(s.get("incidents", []))})
                return _json.dumps(results, indent=2, default=str)

            if sub == "last-cycle":
                import pathlib
                p = pathlib.Path("fortress_cycles.jsonl")
                if not p.exists():
                    return "[fortress] No cycle records yet. Run 'fortress tick' first."
                lines = p.read_text(encoding="utf-8").splitlines()
                last = next((l for l in reversed(lines) if l.strip()), None)
                return last or "[fortress] Empty cycle log."

            if sub == "problems":
                import pathlib
                p = pathlib.Path("fortress_cycles.jsonl")
                if not p.exists():
                    return "[fortress] No cycle records yet."
                incidents = []
                lines = p.read_text(encoding="utf-8").splitlines()
                for line in lines[-20:]:
                    try:
                        obj = _json.loads(line)
                        incidents.extend(obj.get("incidents", []))
                    except Exception:
                        pass
                return _json.dumps(incidents[-10:], indent=2, default=str) if incidents else "No recent incidents."

            if sub == "metrics":
                import pathlib
                p = pathlib.Path("fortress_metrics.json")
                if not p.exists():
                    return "[fortress] No metrics yet. Run 'fortress tick' first."
                return p.read_text(encoding="utf-8")

            return (
                "Fortress Cycle commands:\n"
                "  fortress status         — kernel + universe + evolution queue status\n"
                "  fortress tick           — run one FortressCycle\n"
                "  fortress run [N]        — run N FortressCycles (default 3)\n"
                "  fortress last-cycle     — show last recorded cycle summary\n"
                "  fortress problems       — show recent incidents\n"
                "  fortress metrics        — show rolling fortress_metrics.json"
            )
        except Exception as exc:
            return f"[fortress] FortressCycle not available: {exc}"

    # ── Universe Registry handler (additive) ──────────────────────────────────

    def _handle_universe(self, cmd: str) -> str:
        """Route 'universe ...' commands to the UniverseRegistry."""
        import json as _json
        lower = cmd.strip().lower()
        sub = lower[len("universe"):].strip() if lower.startswith("universe") else lower

        try:
            from modules.universe_registry import get_universe_registry
            registry = get_universe_registry()

            if sub in ("", "list"):
                return _json.dumps(registry.to_dict(), indent=2, default=str)

            if sub.startswith("describe ") or sub.startswith("get "):
                uid = sub.split(None, 1)[1].strip()
                u = registry.get_universe(uid)
                if u is None:
                    return f"[universe] Unknown universe id: {uid}"
                from dataclasses import asdict
                return _json.dumps(asdict(u), indent=2, default=str)

            if sub == "stats":
                return _json.dumps(registry.stats(), indent=2, default=str)

            return (
                "Universe commands:\n"
                "  universe list               — list all enabled universes\n"
                "  universe describe <id>       — describe a specific universe\n"
                "  universe stats               — registry summary"
            )
        except Exception as exc:
            return f"[universe] UniverseRegistry not available: {exc}"

    # ── Evolution Queue handler (additive) ────────────────────────────────────

    def _handle_evolution_queue(self, cmd: str) -> str:
        """Route 'evq ...' / 'evolution-queue ...' commands to the EvolutionQueue."""
        import json as _json
        lower = cmd.strip().lower()
        for prefix in ("evolution-queue", "evo-queue", "evq"):
            if lower.startswith(prefix):
                sub = lower[len(prefix):].strip()
                break
        else:
            sub = lower

        try:
            from modules.evolution_queue import get_evolution_queue
            queue = get_evolution_queue()

            if sub in ("", "status", "stats"):
                return _json.dumps(queue.stats(), indent=2, default=str)

            if sub in ("pending", "list-pending"):
                items = queue.list_pending(limit=20)
                return _json.dumps([i.to_dict() for i in items], indent=2, default=str)

            if sub.startswith("list"):
                parts = sub.split()
                status_filter = parts[1] if len(parts) > 1 else None
                items = queue.list_all(
                    status=status_filter,  # type: ignore[arg-type]
                    limit=30,
                )
                return _json.dumps([i.to_dict() for i in items], indent=2, default=str)

            return (
                "Evolution Queue commands:\n"
                "  evq status              — queue stats\n"
                "  evq pending             — list pending proposals\n"
                "  evq list [STATUS]       — list all items (optional: PROPOSED|APPLIED|REJECTED)"
            )
        except Exception as exc:
            return f"[evq] EvolutionQueue not available: {exc}"

    # ── EnvStateManager handler (additive) ───────────────────────────────────

    def _handle_env_state(self, cmd: str) -> str:
        """Route 'env-state ...' commands."""
        lower = cmd.strip().lower()
        for prefix in ("envstate", "env-state"):
            if lower.startswith(prefix):
                sub = lower[len(prefix):].strip()
                break
        else:
            sub = lower

        try:
            from modules.env_state import get_env_state_manager as _gesm
            mgr = _gesm(knowledge_db=getattr(self.core, "db", None) if self.core else None)
            if sub in ("", "status"):
                import json as _json
                return _json.dumps(mgr.status(), indent=2, default=str)
            if sub == "save":
                ok = mgr.save()
                return "State saved." if ok else "State save failed."
            if sub == "load":
                ok = mgr.load()
                return "State loaded." if ok else "State not found on disk."
            if sub in ("snapshot", "show"):
                return mgr.to_json(indent=2)
            return (
                "Env-state commands:\n"
                "  env-state status    — session & runtime summary\n"
                "  env-state snapshot  — full state envelope JSON\n"
                "  env-state save      — write state to disk\n"
                "  env-state load      — reload state from disk"
            )
        except Exception as exc:
            return f"[env-state] EnvStateManager not available: {exc}"

    # ── EnvAdapterRegistry handler (additive) ────────────────────────────────

    def _handle_env_adapter(self, cmd: str) -> str:
        """Route 'env-adapter ...' commands."""
        lower = cmd.strip().lower()
        for prefix in ("envadapter", "env-adapter"):
            if lower.startswith(prefix):
                sub = lower[len(prefix):].strip()
                break
        else:
            sub = lower

        try:
            from modules.env_adapter import get_env_adapter_registry as _gear
            reg = _gear(knowledge_db=getattr(self.core, "db", None) if self.core else None)
            if sub in ("", "status"):
                import json as _json
                return _json.dumps(reg.status(), indent=2, default=str)
            if sub.startswith("caps") or sub.startswith("capabilities"):
                import json as _json
                return _json.dumps(reg.capabilities(), indent=2, default=str)
            if sub == "learn":
                results = reg.learn(force=True)
                return f"Learning complete — {len(results)} adapters probed."
            return (
                "Env-adapter commands:\n"
                "  env-adapter status        — registered adapters & last learn time\n"
                "  env-adapter capabilities  — full merged capability dict\n"
                "  env-adapter learn         — run extended environment probe now"
            )
        except Exception as exc:
            return f"[env-adapter] EnvAdapterRegistry not available: {exc}"

    # ── NiblitRuntime handler (additive) ─────────────────────────────────────

    def _handle_niblit_runtime(self, cmd: str) -> str:
        """Route 'niblit-runtime ...' / 'nrt ...' commands."""
        lower = cmd.strip().lower()
        for prefix in ("niblit-runtime", "nrt"):
            if lower.startswith(prefix):
                sub = lower[len(prefix):].strip()
                break
        else:
            sub = lower

        try:
            from modules.niblit_runtime import get_niblit_runtime as _gnr
            rt = _gnr(
                knowledge_db=getattr(self.core, "db", None) if self.core else None,
                env_adapter_registry=getattr(self.core, "env_adapter_registry", None) if self.core else None,
                env_state_manager=getattr(self.core, "env_state_manager", None) if self.core else None,
            )
            if sub in ("", "status"):
                import json as _json
                return _json.dumps(rt.status(), indent=2, default=str)
            if sub == "improve":
                spec = rt.improve()
                return f"Runtime improved → level {spec.level:.4f}"
            if sub in ("history", "growth"):
                import json as _json
                return _json.dumps(rt.growth_history()[-10:], indent=2, default=str)
            if sub.startswith("spec"):
                import json as _json
                return _json.dumps(rt.spec.to_dict(), indent=2, default=str)
            return (
                "Niblit runtime commands:\n"
                "  nrt status    — runtime level, components, improvement history\n"
                "  nrt improve   — trigger one improvement cycle now\n"
                "  nrt history   — last 10 growth events\n"
                "  nrt spec      — current RuntimeSpec (capabilities & compat rules)"
            )
        except Exception as exc:
            return f"[niblit-runtime] NiblitRuntime not available: {exc}"

    # ── Game engine handler (additive) ────────────────────────────────────────

    def _handle_game(self, cmd: str) -> str:
        """Route 'game ...' commands to the GameEngine via NiblitCore._cmd_game().

        Strips the leading 'game' token and delegates.
        Falls back directly to the GameEngine singleton if core is unavailable.
        """
        stripped = cmd.strip()
        if stripped.lower().startswith("game"):
            stripped = stripped[4:].lstrip()

        if self.core and hasattr(self.core, "_cmd_game"):
            return safe_call(lambda: self.core._cmd_game(stripped))

        try:
            from modules.game_engine import get_game_engine as _gge
            return _gge().status() if not stripped else "[game] Core not available"
        except Exception as exc:
            return f"[game] GameEngine not available: {exc}"

    # ── Universal file manager handler (additive) ─────────────────────────────

    def _handle_file(self, cmd: str) -> str:
        """Route 'file ...' commands to the UniversalFileManager via NiblitCore._cmd_file().

        Strips the leading 'file' token and delegates.
        Falls back directly to the UniversalFileManager singleton if core is unavailable.
        """
        stripped = cmd.strip()
        if stripped.lower().startswith("file"):
            stripped = stripped[4:].lstrip()

        if self.core and hasattr(self.core, "_cmd_file"):
            return safe_call(lambda: self.core._cmd_file(stripped))

        try:
            from modules.universal_file_manager import get_file_manager as _gfm
            return _gfm().status() if not stripped else "[file] Core not available"
        except Exception as exc:
            return f"[file] UniversalFileManager not available: {exc}"

    # ── HFBrain handler (additive) ────────────────────────────────────────────

    def _handle_hf_brain(self, cmd: str) -> str:
        """Route 'hf-status/enable/disable/ask ...' commands to HFBrain."""
        lower = cmd.strip().lower()

        # Resolve HFBrain instance — prefer brain.hf_brain, fallback to core.hf
        hf = None
        if self.core:
            hf = (getattr(self.core, "hf_brain", None)
                  or getattr(self.core, "hf", None)
                  or getattr(getattr(self.core, "brain", None), "hf_brain", None))

        if lower == "hf-status":
            if hf is None:
                return "⚫ HFBrain not loaded (set HF_TOKEN or HF_API_KEY env var)"
            enabled = getattr(hf, "enabled", False)
            model = getattr(hf, "model", "unknown")
            token_set = bool(getattr(hf, "token", None))
            return (f"🤗 **HFBrain**\n"
                    f"  Enabled   : {'✅' if enabled else '⚫'}\n"
                    f"  Model     : {model}\n"
                    f"  Token set : {'✅' if token_set else '❌'}")

        if lower.startswith("hf-enable"):
            if hf is None:
                return "⚫ HFBrain not loaded"
            hf.enable()
            return "✅ HFBrain enabled"

        if lower.startswith("hf-disable"):
            if hf is None:
                return "⚫ HFBrain not loaded"
            hf.disable()
            return "✅ HFBrain disabled"

        if lower.startswith("hf-ask"):
            prompt = cmd.strip()[len("hf-ask"):].strip()
            if not prompt:
                return "Usage: hf-ask <your prompt>"
            if hf is None:
                return "⚫ HFBrain not loaded (set HF_TOKEN or HF_API_KEY)"
            try:
                return hf.ask_single(prompt)
            except Exception as exc:
                return f"[HFBrain error] {exc}"

        return "Usage: hf-status | hf-enable | hf-disable | hf-ask <prompt>"

    # ── LLM Provider Switch handler ───────────────────────────────────────────

    def _handle_llm_provider(self, cmd: str) -> str:
        """Route ``llm-provider ...`` commands.

        Subcommands::

            llm-provider qwen       — set local Qwen brain as primary (default)
            llm-provider llama3     — switch local preset to Llama 3.2 and keep local provider active
            llm-provider anthropic  — set Anthropic Claude as primary
            llm-provider ruflo      — set Ruflo HTTP bridge as primary
            llm-provider hf         — set HuggingFace as primary
            llm-provider status     — show active provider and availability
        """
        lower = cmd.strip().lower()
        arg = lower.replace("llm-provider", "").strip()

        try:
            from modules.llm_provider_manager import get_llm_provider_manager
            mgr = get_llm_provider_manager()

            # Also wire brain refs in case they were set after manager creation
            brain = getattr(self.core, "brain", None) if self.core else None
            if brain:
                mgr.wire(
                    hf_brain=getattr(brain, "hf_brain", None),
                    claude=getattr(brain, "claude", None),
                    local_brain=getattr(brain, "local_brain", None),
                )
        except Exception as exc:
            return f"❌ LLMProviderManager unavailable: {exc}"

        if arg == "status":
            s = mgr.status()
            hf_flag = "✅" if s["hf"] else "❌"
            ant_flag = "✅" if s["anthropic"] else "❌"
            qwen_flag = "✅" if s["qwen"] else "❌"
            ruflo_flag = "✅" if s.get("ruflo") else "❌"
            hf_active = "← active" if s["active"] == "hf" else ""
            ant_active = "← active" if s["active"] == "anthropic" else ""
            qwen_active = "← active" if s["active"] == "qwen" else ""
            ruflo_active = "← active" if s["active"] == "ruflo" else ""
            local_hint = ""
            try:
                lb = getattr(self.core, "local_brain", None) if self.core else None
                if lb is not None and hasattr(lb, "status"):
                    st = lb.status()
                    tmpl = str(st.get("gguf_chat_template", "")).strip().lower()
                    if tmpl == "llama3":
                        local_hint = "llama3"
                    elif tmpl == "qwen":
                        local_hint = "qwen"
                    elif tmpl:
                        local_hint = f"{tmpl} (custom)"
            except Exception as exc:
                log.debug("[LLMProvider] local preset probe failed: %s", exc)
                local_hint = ""
            local_line = (
                f"• Local preset: **{local_hint}** "
                f"(switch: `llm-provider llama3` or `local-model switch qwen|llama3`)\n"
                if local_hint
                else "• Local preset: use `local-model status` "
                     "(switch: `llm-provider llama3` or `local-model switch qwen|llama3`)\n"
            )
            return (
                f"**LLM Provider Status**\n"
                f"• Active provider: **{s['active']}**\n"
                f"• HuggingFace  {hf_flag}  (model: {s['hf_model']}) {hf_active}\n"
                f"• Anthropic    {ant_flag}  (model: {s['anthropic_model']}) {ant_active}\n"
                f"• Qwen Local   {qwen_flag}  (model: {s['qwen_model']}) {qwen_active}\n"
                f"• Ruflo HTTP   {ruflo_flag}  (model: {s.get('ruflo_model', 'n/a')}) {ruflo_active}\n"
                f"{local_line}"
                f"\nSwitch provider: `llm-provider hf`, `llm-provider anthropic`, `llm-provider ruflo`, or `llm-provider qwen`\n"
                f"Switch local model: `llm-provider llama3` or `local-model switch qwen|llama3`"
            )

        if arg in ("llama3", "llama"):
            try:
                from modules.local_brain import swap_local_brain
                new_lb = swap_local_brain("llama3")
                if self.core is not None:
                    self.core.local_brain = new_lb
                    brain = getattr(self.core, "brain", None)
                    if brain is not None:
                        brain.local_brain = new_lb
                    try:
                        from modules.brain_router import get_brain_router
                        br = get_brain_router()
                        br.local_brain = new_lb
                    except Exception as exc:
                        log.debug("[LLMProvider] BrainRouter local_brain rewire skipped: %s", exc)
                mgr.wire(local_brain=new_lb)
                mgr.switch("qwen")
                st = new_lb.status()
                return (
                    "✅ Local provider switched to Llama 3.2 preset (`llama3`).\n"
                    f"• Model path: {st.get('model_name', '?')}\n"
                    f"• Chat template: {st.get('gguf_chat_template', '?')}\n"
                    "⚠️ If using HTTP backend, restart llama-server with the Llama model first."
                )
            except Exception as exc:
                log.exception("[LLMProvider] Failed llama3 preset switch: %s", exc)
                return "❌ Failed to switch local preset to llama3."

        if arg == "qwen":
            try:
                from modules.local_brain import swap_local_brain
                new_lb = swap_local_brain("qwen")
                if self.core is not None:
                    self.core.local_brain = new_lb
                    brain = getattr(self.core, "brain", None)
                    if brain is not None:
                        brain.local_brain = new_lb
                    try:
                        from modules.brain_router import get_brain_router
                        br = get_brain_router()
                        br.local_brain = new_lb
                    except Exception as exc:
                        log.debug("[LLMProvider] BrainRouter local_brain rewire skipped: %s", exc)
                mgr.wire(local_brain=new_lb)
                mgr.switch("qwen")
                st = new_lb.status()
                return (
                    "✅ Local provider switched to Qwen preset (`qwen`).\n"
                    f"• Model path: {st.get('model_name', '?')}\n"
                    f"• Chat template: {st.get('gguf_chat_template', '?')}"
                )
            except Exception as exc:
                log.exception("[LLMProvider] Failed qwen preset switch: %s", exc)
                return "❌ Failed to switch local preset to qwen."

        if arg in ("hf", "anthropic", "ruflo"):
            return mgr.switch(arg)

        return "Usage: llm-provider hf|anthropic|ruflo|qwen|llama3|status"

    # ── Chat Memory handler (LLM inference provider memory) ───────────────────

    def _handle_chat_memory(self, cmd: str) -> str:
        """Route 'chat-memory ...' commands to LLMChatMemory.

        Subcommands::

            chat-memory status  — show message count, session info
            chat-memory recent  — show last 5 messages
            chat-memory trim    — trim to most recent 200 messages
            chat-memory clear   — delete all chat history
        """
        sub = cmd.strip().lower().replace("chat-memory", "").strip()

        try:
            from modules.llm_chat_memory import get_llm_chat_memory
            mem = get_llm_chat_memory()
        except Exception as exc:
            return f"[chat-memory] Not available: {exc}"

        if not sub or sub == "status":
            s = mem.status()
            return (
                "💬 **LLM Chat Memory**\n"
                f"• Messages stored: {s['message_count']}\n"
                f"• Session: {s['session_id']}\n"
                f"• Paused: {'⏸️ Yes' if s['paused'] else '🟢 No'}\n"
                f"• DB: {s['db_path']}\n\n"
                "This memory is visible to the LLM inference provider across sessions.\n"
                "When you toggle-llm off/on, all history is preserved and reloaded."
            )

        if sub == "recent":
            messages = mem.load_messages(limit=5)
            if not messages:
                return "💬 No chat history yet."
            lines = ["💬 **Recent Chat History** (last 5 messages)\n"]
            for msg in messages:
                role = msg["role"]
                icon = "👤" if role == "user" else "🤖"
                content = msg["content"][:150]
                lines.append(f"{icon} **{role}**: {content}")
            return "\n".join(lines)

        if sub == "trim":
            deleted = mem.trim(keep=200)
            return f"✅ Trimmed {deleted} old messages. Kept most recent 200."

        if sub == "clear":
            mem.clear()
            return "🗑️ All chat history cleared. The LLM will start fresh next session."

        return (
            "Usage: chat-memory [status|recent|trim|clear]\n"
            "  status — message count and session info\n"
            "  recent — last 5 messages\n"
            "  trim   — keep only the most recent 200 messages\n"
            "  clear  — delete all chat history"
        )

    # ── LLM Training Agent handler ────────────────────────────────────────────

    def _handle_llm_train(self, cmd: str) -> str:
        """Route 'llm-train ...' commands to LLMTrainingAgent.

        Subcommands::

            llm-train status  — show agent status and capabilities
            llm-train gaps    — detect knowledge gaps that need training
            llm-train run     — execute one LLM-assisted training cycle
        """
        sub = cmd.strip().lower().replace("llm-train", "").strip()

        try:
            from modules.llm_training_agent import get_llm_training_agent
        except Exception as exc:
            return f"[llm-train] Module not available: {exc}"

        # Resolve components for the agent
        brain = getattr(self.core, "brain", None) if self.core else None
        hf = getattr(brain, "hf_brain", None) if brain else None
        bt = getattr(brain, "brain_trainer", None) if brain else None
        kb = getattr(self.core, "db", None) if self.core else None
        ale = getattr(self.core, "autonomous_engine", None) if self.core else None

        gc = None
        try:
            from modules.graded_curriculum import get_graded_curriculum
            gc = get_graded_curriculum()
        except Exception:
            pass

        agent = get_llm_training_agent(
            brain_trainer=bt,
            hf_brain=hf,
            knowledge_db=kb,
            ale=ale,
            graded_curriculum=gc,
        )

        if not sub or sub == "status":
            s = agent.status()
            return (
                "🎓 **LLM Training Agent**\n"
                f"• Total cycles: {s['total_cycles']}\n"
                f"• Training pairs generated: {s['total_pairs_generated']}\n"
                f"• Topics trained recently: {s['recently_trained_topics']}\n"
                f"• HFBrain available: {'✅' if s['hf_brain_available'] else '❌'}\n"
                f"• BrainTrainer available: {'✅' if s['brain_trainer_available'] else '❌'}\n"
                f"• KnowledgeDB available: {'✅' if s['knowledge_db_available'] else '❌'}\n\n"
                "This agent asks the LLM to generate training data for knowledge gaps.\n"
                "Use 'llm-train gaps' to see current gaps, 'llm-train run' to train."
            )

        if sub == "gaps":
            gaps = agent.detect_gaps()
            if not gaps:
                return "✅ No knowledge gaps detected — training is up to date!"
            lines = ["🔍 **Knowledge Gaps** (topics needing LLM training)\n"]
            for i, gap in enumerate(gaps, 1):
                count = agent.count_facts(gap)
                lines.append(f"  {i}. {gap} ({count} facts)")
            lines.append(f"\nRun 'llm-train run' to request training data from the LLM.")
            return "\n".join(lines)

        if sub == "run":
            if not hf or not hf.is_enabled():
                return "❌ LLM is not available. Enable it with 'toggle-llm on' first."
            result = agent.run_training_cycle()
            return f"🎓 **Training Complete**\n\n{result}"

        return (
            "Usage: llm-train [status|gaps|run]\n"
            "  status — show agent capabilities\n"
            "  gaps   — detect knowledge gaps\n"
            "  run    — generate training data from LLM for detected gaps"
        )

    # ── Deployment Bridge handler (additive) ──────────────────────────────────

    def _handle_deploy_bridge(self, cmd: str) -> str:
        """Route 'deploy-bridge ...' commands to DeploymentBridge."""
        sub = cmd.strip()
        for prefix in ("deployment-bridge", "deploy-bridge"):
            if sub.lower().startswith(prefix):
                sub = sub[len(prefix):].strip()
                break

        bridge = getattr(self.core, "deployment_bridge", None)
        if bridge is None:
            try:
                from modules.deployment_bridge import get_deployment_bridge
                bridge = get_deployment_bridge()
            except Exception as exc:
                return f"[deploy-bridge] Not available: {exc}"

        sub_lower = sub.lower()
        if not sub or sub_lower == "status":
            return bridge.status()
        if sub_lower == "save":
            return bridge.save(self.core) if self.core else bridge.status()
        if sub_lower == "load":
            return bridge.load(self.core) if self.core else "[deploy-bridge] Core not available"
        return (f"[deploy-bridge] Commands: status | save | load\n{bridge.status()}")

    # ── Autonomous Network handler (additive) ─────────────────────────────────

    def _handle_autonomous_network(self, cmd: str) -> str:
        """Route 'net ...' / 'autonomous-network ...' commands."""
        sub = cmd.strip()
        for prefix in ("autonomous-network", "net"):
            if sub.lower().startswith(prefix):
                sub = sub[len(prefix):].strip()
                break

        net = getattr(self.core, "autonomous_network", None)
        if net is None:
            try:
                from modules.autonomous_network import get_autonomous_network
                net = get_autonomous_network(core=self.core)
            except Exception as exc:
                return f"[net] Not available: {exc}"

        sub_lower = sub.lower()
        if not sub or sub_lower == "status":
            return net.status()
        if sub_lower == "start":
            net.start()
            return "✅ Autonomous network loops started"
        if sub_lower == "stop":
            net.stop()
            return "⏹ Autonomous network loops stopped"
        if sub_lower == "reflect":
            return net.reflect()
        if sub_lower.startswith("register "):
            url = sub[len("register "):].strip()
            net.register(url)
            return f"✅ Registered endpoint: {url}"
        return f"[net] Commands: status | start | stop | reflect | register <url>\n{net.status()}"

    # ── Module Autonomy handler (additive) ────────────────────────────────────

    def _handle_module_autonomy(self, cmd: str) -> str:
        """Route 'autonomy ...' / 'module-autonomy ...' commands."""
        sub = cmd.strip()
        for prefix in ("module-autonomy", "autonomy"):
            if sub.lower().startswith(prefix):
                sub = sub[len(prefix):].strip()
                break

        ma = getattr(self.core, "module_autonomy", None)
        if ma is None:
            try:
                from modules.module_autonomy import get_module_autonomy
                ma = get_module_autonomy(core=self.core)
            except Exception as exc:
                return f"[autonomy] Not available: {exc}"

        sub_lower = sub.lower()
        if not sub or sub_lower == "status":
            return ma.report()
        if sub_lower == "start":
            ma.start()
            return "✅ Module autonomy loops started"
        if sub_lower == "stop":
            ma.stop()
            return "⏹ Module autonomy loops stopped"
        if sub_lower.startswith("module "):
            name = sub[len("module "):].strip()
            return ma.module_status(name)
        return f"[autonomy] Commands: status | start | stop | module <name>\n{ma.report()}"

    def _handle_agents(self, cmd: str) -> str:
        """Route 'agents ...' commands to core._cmd_agents().

        Strips the leading 'agents' token and delegates.
        """
        stripped = cmd.strip()
        if stripped.lower().startswith("agents"):
            stripped = stripped[6:].lstrip()

        if self.core and hasattr(self.core, "_cmd_agents"):
            return safe_call(lambda: self.core._cmd_agents(stripped))
        return "[agents] Phase-2 agent architecture not available (core not initialised)"

    # ── Self-enhancement handler (additive) ───────────────────────────────────

    def _handle_self_enhance(self, cmd: str) -> str:
        """Route 'self-enhance ...' to core._cmd_self_enhance()."""
        stripped = cmd.strip()
        for prefix in ("self-enhance", "self enhance"):
            if stripped.lower().startswith(prefix):
                stripped = stripped[len(prefix):].lstrip()
                break

        if self.core and hasattr(self.core, "_cmd_self_enhance"):
            return safe_call(lambda: self.core._cmd_self_enhance(stripped))
        return "[self-enhance] Not available (core not initialised)"

    # ── Meta-confidence handler (additive) ────────────────────────────────────

    def _handle_confidence(self, cmd: str) -> str:
        """Handle 'confidence [snapshot|tree|rich]' commands.

        Commands::

            confidence              — overall confidence snapshot (default)
            confidence snapshot     — same as above
            confidence tree         — full parse tree by category (JSON)
            confidence rich         — extended evaluation with provenance sources

        Delegates to core._cmd_confidence() which reads from the live
        Metacognition module.
        """
        stripped = cmd.strip()
        if stripped.lower().startswith("confidence"):
            stripped = stripped[len("confidence"):].lstrip()

        mode = stripped.lower() if stripped else "snapshot"
        if mode not in ("snapshot", "tree", "rich"):
            mode = "snapshot"

        if self.core and hasattr(self.core, "_cmd_confidence"):
            return safe_call(lambda: self.core._cmd_confidence(mode))
        return "[confidence] Metacognition not available (core not initialised)"

    # ── FilteredSwingTraderV3 handler (additive) ──────────────────────────────

    def _handle_trading_swing(self, cmd: str) -> str:
        """Handle 'trading swing ...' commands for FilteredSwingTraderV3.

        Commands::

            trading swing status    — strategy status (default)
            trading swing legs [N]  — last N trade legs (default 10)
            trading swing explain   — explain last entry signal
        """
        stripped = cmd.strip()
        # Strip leading 'trading swing' or 'trading' prefix
        for prefix in ("trading swing", "trading"):
            if stripped.lower().startswith(prefix):
                stripped = stripped[len(prefix):].lstrip()
                break

        lower = stripped.lower()

        if not lower or lower == "status":
            if self.core and hasattr(self.core, "_cmd_swing_status"):
                return safe_call(self.core._cmd_swing_status)
            return "[trading swing] Not available"

        if lower.startswith("legs"):
            parts = lower.split()
            try:
                n = int(parts[1]) if len(parts) > 1 else 10
            except (ValueError, IndexError):
                n = 10
            if self.core and hasattr(self.core, "_cmd_swing_legs"):
                return safe_call(lambda: self.core._cmd_swing_legs(n))
            return "[trading swing] Not available"

        if lower.startswith("explain"):
            if self.core and hasattr(self.core, "_cmd_swing_explain"):
                return safe_call(self.core._cmd_swing_explain)
            return "[trading swing] Not available"

        return (
            "[trading swing] Unknown sub-command.\n"
            "  trading swing status   — strategy status\n"
            "  trading swing legs [N] — last N trade legs\n"
            "  trading swing explain  — explain last entry signal"
        )

    # ── Background trainer handler (additive) ─────────────────────────────────

    def _handle_trainer(self, cmd: str) -> str:
        """Handle 'trainer status' command (additive).

        Commands::

            trainer         — BackgroundTrainer status
            trainer status  — same as above
        """
        if self.core and hasattr(self.core, "_cmd_trainer_status"):
            return safe_call(self.core._cmd_trainer_status)
        return "[trainer] BackgroundTrainer not available"

    # ── Graded Curriculum handler (additive) ──────────────────────────────────

    def _handle_curriculum(self, cmd: str) -> str:
        """Handle 'curriculum <sub-command>' for education-system learning progression.

        Commands::

            curriculum              — show current grade and progress
            curriculum status       — same as above
            curriculum topics       — list topics for the current grade
            curriculum exam         — run the grade exam right now
            curriculum advance      — manually advance one grade (admin/testing)
        """
        gc = (
            getattr(self.core, "graded_curriculum", None)
            if self.core else None
        )
        if gc is None:
            return "[curriculum] GradedCurriculum not available"

        stripped = cmd.strip()
        # strip leading "curriculum" keyword
        if stripped.lower().startswith("curriculum"):
            stripped = stripped[len("curriculum"):].lstrip()
        sub = stripped.lower()

        if sub in ("", "status"):
            st = gc.status()
            lines = [
                f"🎓 **Curriculum — {st['current_grade']}** (Level {st['level']}/{st['max_level']})",
                f"   {st['description']}",
                f"   Topics this grade: {len(st['topics'])}",
                f"   Pass score required: {int(st['passing_score'] * 100)}%  |  Min facts/topic: {st['min_facts_per_topic']}",
                f"   Exams run so far: {st['exam_history_count']}",
            ]
            return "\n".join(lines)

        if sub == "topics":
            grade = gc.current_grade
            topic_lines = "\n".join(f"  • {t}" for t in grade.topics)
            return (
                f"**{grade.name} Topics:**\n{topic_lines}\n"
                f"_(studying these so background research covers them)_"
            )

        if sub == "exam":
            result = safe_call(gc.run_exam)
            if not result:
                return "[curriculum] Exam failed to run"
            passed_str = "✅ PASSED" if result.get("passed") else "❌ NOT YET"
            score_pct = int(result.get("score", 0) * 100)
            topics_p = result.get("topics_passed", 0)
            topics_t = result.get("topics_total", 0)
            lines = [
                f"**Exam result — {result.get('grade')}:** {passed_str}",
                f"Score: {score_pct}%  ({topics_p}/{topics_t} topics passed)",
            ]
            for topic, ts in result.get("topic_scores", {}).items():
                icon = "✅" if ts["passed"] else "❌"
                lines.append(
                    f"  {icon} {topic}: {ts['facts_found']}/{ts['required']} facts"
                )
            if result.get("passed") and result.get("level", 0) < gc.status()["max_level"]:
                lines.append(f"\n🎓 Advanced to **{gc.current_grade.name}**!")
            return "\n".join(lines)

        if sub == "advance":
            msg = safe_call(gc.advance_manual)
            return str(msg or "[curriculum] Advance failed")

        return (
            "[curriculum] Unknown sub-command. Try: status | topics | exam | advance"
        )

    def _handle_civilization(self, cmd: str) -> str:
        """Handle 'civilization <sub-command>' for the STACA multi-agent framework.

        Commands::

            civilization            — status overview
            civilization status     — same as above
            civilization cycle      — run one manual civilization cycle
            civilization agents     — list active agents and roles
            civilization evolve     — trigger one population evolution step
            civilization top        — show top agents by reputation score
            civilization findings   — show accumulated research insights
        """
        civ = (
            getattr(self.core, "civilization", None)
            if self.core else None
        )
        if civ is None:
            return "[civilization] CivilizationController not available (STACA not initialised)"

        stripped = cmd.strip()
        for prefix in ("civilization", "civ"):
            if stripped.lower().startswith(prefix):
                stripped = stripped[len(prefix):].lstrip()
                break
        sub = stripped.lower()

        if sub in ("", "status"):
            st = civ.get_status()
            agent_count = st.get("agents_active", 0)
            insights_buffered = len(civ._insights_buffer)
            metrics_summary = {}
            if civ._metrics:
                try:
                    metrics_summary = civ._metrics.get_summary()
                except Exception:
                    pass
            lines = [
                "🏛️ **Civilization (STACA) Status**",
                f"   Running:         {st['running']}",
                f"   Cycles complete: {st['cycle_count']}",
                f"   Agents active:   {agent_count}",
                f"   Insights buffered: {insights_buffered}",
            ]
            if metrics_summary:
                lines.append(
                    f"   Avg tasks/cycle: {metrics_summary.get('avg_tasks', 0):.1f}"
                )
            if civ._reputation:
                try:
                    top = civ._reputation.top_agents(n=3)
                    if top:
                        lines.append("   Top agents:")
                        for a in top[:3]:
                            lines.append(
                                f"     • {a['agent_id'][:8]}… rep={a.get('reputation', 0):.3f}"
                            )
                except Exception:
                    pass
            return "\n".join(lines)

        if sub == "cycle":
            result = safe_call(civ.run_cycle)
            if not result:
                return "[civilization] Cycle failed to run"
            return (
                f"✅ Civilization cycle {result['cycle']} complete — "
                f"agents={result['agents_active']} "
                f"tasks={result['tasks_completed']} "
                f"insights={result['new_insights']} "
                f"({result['elapsed_ms']:.1f} ms)"
            )

        if sub == "agents":
            pm = civ._pop_manager
            if pm is None:
                return "[civilization] PopulationManager not available"
            agents = pm.get_agents()
            if not agents:
                return "[civilization] No agents in population yet"
            lines = [f"👥 **Active Agents ({len(agents)})**"]
            for a in agents:
                lines.append(
                    f"  • {a['agent_id'][:8]}… role={a['role']} status={a['status']}"
                )
            return "\n".join(lines)

        if sub == "evolve":
            result = safe_call(civ._run_evolution_step)
            if isinstance(result, str) and result.startswith("[ERROR::"):
                return f"[civilization] Evolution step failed: {result}"
            return "✅ Population evolution step complete"

        if sub == "top":
            rep = civ._reputation
            if rep is None:
                return "[civilization] ReputationEngine not available"
            try:
                top = rep.top_agents(n=5)
            except Exception as e:
                return f"[civilization] Reputation query failed: {e}"
            if not top:
                return "[civilization] No reputation data yet — run a cycle first"
            lines = ["🏆 **Top Agents by Reputation**"]
            for a in top:
                lines.append(
                    f"  • {a['agent_id'][:8]}… role={a.get('role','?')} rep={a.get('reputation',0):.4f}"
                )
            return "\n".join(lines)

        if sub == "findings":
            findings = safe_call(civ.to_findings_dict)
            if not findings:
                return "[civilization] No findings available yet"
            insights = findings.get("new_insights", [])
            if not insights:
                return "[civilization] No insights accumulated yet — run a cycle first"
            lines = [f"🔬 **Civilization Findings ({len(insights)} insights)**"]
            for ins in insights[:10]:
                lines.append(f"  • {ins[:100]}")
            return "\n".join(lines)

        return (
            "[civilization] Unknown sub-command. "
            "Try: status | cycle | agents | evolve | top | findings"
        )

    def _handle_ale(self, cmd: str) -> str:
        """Handle 'ale <sub-command>' for ALE checkpoint / resume / backtrack.

        Commands::

            ale                   — checkpoint status
            ale status            — same as above
            ale checkpoint        — force-save state now
            ale resume            — restore from saved checkpoint
            ale anchor <tag>      — create a named state snapshot
            ale restore <tag>     — restore to a named anchor
            ale anchors           — list saved anchors
            ale backtrack [N]     — step back N steps in history (default 1)
            ale pause             — pause cycle before next step
            ale resume-cycle      — resume a paused cycle
            ale history [N]       — show last N step results (default 20)
            ale incomplete        — list steps incomplete at last shutdown
        """
        stripped = cmd.strip()
        if stripped.lower().startswith("ale"):
            stripped = stripped[3:].lstrip()

        if self.core and hasattr(self.core, "_cmd_ale"):
            return safe_call(lambda: self.core._cmd_ale(stripped))
        return "[ale] ALECheckpointManager not available (core not initialised)"

    def _handle_msg_layer(self, cmd: str) -> str:
        """Route 'msg ...' / 'meta-cognition ...' commands to the MSG Layer.

        Commands::

            msg status            — full MSG Layer snapshot
            msg self              — SelfModel: strengths, weaknesses, cycles
            msg intent            — IntentEngine: current intent + queue
            msg scores            — MetaEvaluator: subsystem scores
            msg allocate          — ResourceAllocator: current allocation
            msg plan              — EvolutionPlanner: pending & committed candidates
            msg rebalance         — trigger resource rebalance now
            msg weakest           — list weakest subsystems
            msg observe <sub> <score>  — feed quality observation (0.0–1.0)
            msg propose <desc>    — add an evolution candidate
        """
        import json as _json
        lower = cmd.strip().lower()
        for prefix in ("meta-cognition", "msg-layer", "msg"):
            if lower.startswith(prefix):
                lower = lower[len(prefix):].lstrip()
                cmd = cmd.strip()[len(prefix):].lstrip()
                break

        try:
            from modules.meta_cognition import get_msg_layer
            msg = get_msg_layer()
        except Exception as exc:
            return f"[MSG] Layer not available: {exc}"

        sub = lower.strip()

        if not sub or sub == "status":
            snap = msg.status()
            return "[MSG] Status:\n" + _json.dumps(snap, indent=2, default=str)

        if sub == "self":
            snap = msg.self_model.snapshot()
            lines = [
                "[MSG] SelfModel Snapshot",
                f"  Cycles tracked : {snap['cycle_count']}",
                f"  Active domains : {snap['active_domains']}",
                f"  Strengths      : {msg.self_model.strengths(5)}",
                f"  Weaknesses     : {msg.self_model.weaknesses(5)}",
            ]
            return "\n".join(lines)

        if sub == "intent":
            snap = msg.intent_engine.snapshot()
            cur = snap.get("current") or {}
            lines = [
                "[MSG] IntentEngine",
                f"  Current intent : {cur.get('label', '—')}",
                f"  Goal           : {cur.get('goal', '—')}",
                f"  Priority       : {cur.get('priority', '—')}",
                f"  Time horizon   : {cur.get('time_horizon', '—')}",
                f"  Resource budget: {cur.get('resource_budget', '—')}",
                f"  Active intents : {snap['active_intents']}",
            ]
            return "\n".join(lines)

        if sub == "scores":
            scores = msg.meta_evaluator.scores()
            lines = ["[MSG] MetaEvaluator — Subsystem Scores:"]
            for name, score in sorted(scores.items(), key=lambda x: x[1]):
                bar = "█" * int(score * 20) + "░" * (20 - int(score * 20))
                lines.append(f"  {name:<14} {bar} {score:.3f}")
            lines.append(f"\n  Weakest  : {msg.meta_evaluator.weakest(3)}")
            lines.append(f"  Strongest: {msg.meta_evaluator.strongest(3)}")
            return "\n".join(lines)

        if sub == "allocate":
            alloc = msg.resource_allocator.get_allocation()
            lines = ["[MSG] ResourceAllocator — Current Allocation:"]
            for bucket, pct in sorted(alloc.items(), key=lambda x: x[1], reverse=True):
                bar = "█" * int(pct * 40) + "░" * (40 - int(pct * 40))
                lines.append(f"  {bucket:<16} {bar} {pct:.1%}")
            return "\n".join(lines)

        if sub == "plan":
            snap = msg.evolution_planner.snapshot()
            lines = [
                "[MSG] EvolutionPlanner",
                f"  Pending candidates : {snap['pending_candidates']}",
                f"  Committed total    : {snap['committed_total']}",
                f"  Avg historical gain: {snap['avg_historical_gain']}",
                "  Recent committed:",
            ]
            for c in snap.get("recent_committed", []):
                lines.append(f"    [{c['status']}] {c['description'][:60]} "
                             f"(gain={c['expected_gain']:.2f})")
            return "\n".join(lines)

        if sub == "rebalance":
            scores = msg.meta_evaluator.scores()
            msg.resource_allocator.rebalance(meta_scores=scores)
            alloc = msg.resource_allocator.get_allocation()
            return "[MSG] Rebalanced. New allocation: " + str(
                {k: f"{v:.0%}" for k, v in alloc.items()}
            )

        if sub == "weakest":
            weakest = msg.meta_evaluator.weakest(5)
            return "[MSG] Weakest subsystems: " + ", ".join(weakest)

        if sub.startswith("observe "):
            parts = sub.split()
            if len(parts) >= 3:
                subsystem = parts[1]
                try:
                    score = float(parts[2])
                    msg.meta_evaluator.observe(subsystem, score)
                    return f"[MSG] Observation recorded: {subsystem}={score:.3f}"
                except ValueError:
                    pass
            return "[MSG] Usage: msg observe <subsystem> <score>"

        if sub.startswith("propose "):
            desc = cmd[len("propose "):].strip()
            if not desc:
                return "[MSG] Usage: msg propose <description>"
            candidate = msg.evolution_planner.propose(
                description=desc,
                expected_gain=0.1,
                risk=0.1,
            )
            return f"[MSG] Evolution candidate proposed: id={candidate.id}"

        return (
            "[MSG] Unknown sub-command. Available: status | self | intent | "
            "scores | allocate | plan | rebalance | weakest | "
            "observe <sub> <score> | propose <desc>"
        )

    def _handle_brain(self, cmd: str) -> str:
        """Handle 'brain [status|mode <m>]' commands — Hybrid Brain Architecture.

        Usage::

            brain                    # show status
            brain status             # show status
            brain mode local         # route all prompts to Qwen local brain
            brain mode balanced      # smart routing (default)
            brain mode power         # hybrid always (local draft + cloud refine)
            brain mode offline       # no cloud calls at all
        """
        import json
        lower = cmd.strip().lower()
        # Strip prefix
        for prefix in ("brain-mode", "brain mode", "brain-status", "brain status", "brain"):
            if lower.startswith(prefix):
                sub = lower[len(prefix):].strip()
                break
        else:
            sub = ""

        try:
            from modules.brain_router import get_brain_router
            br = get_brain_router()
        except Exception as _br_err:
            return f"BrainRouter unavailable: {_br_err}"

        if sub.startswith("mode "):
            _new_mode = sub[len("mode "):].strip()
            try:
                br.set_mode(_new_mode)
                return f"🧠 BrainRouter mode → {_new_mode}"
            except ValueError as _ve:
                return f"❌ {_ve}"

        # status (default)
        lb = getattr(self.core, "local_brain", None)
        lb_info = lb.status() if lb else {}
        st = br.stats()
        lines = [
            "🧠 Hybrid Brain Architecture",
            f"  Mode          : {st['mode']}",
            f"  Local Brain   : {'✅ loaded' if lb_info.get('loaded') else '⏳ pending (lazy load)'}",
            f"  Local model   : {lb_info.get('model_name', 'qwen2.5-0.5b-instruct-q4_k_m.gguf')}",
            f"  Cloud brain   : {'✅ available' if st['cloud_available'] else '❌ unavailable'}",
            f"  Routing stats : {json.dumps(st.get('routing_counts', {}))}",
            f"  Routing %     : {json.dumps(st.get('routing_pct', {}))}",
        ]
        if lb_info.get("load_error"):
            lines.append(f"  Load error    : {lb_info['load_error']}")
        return "\n".join(lines)

    def _handle_qwen(self, cmd: str) -> str:
        """Handle 'qwen <sub-command>' — Qwen local copilot, memory manager, and coach.

        Sub-commands::

            qwen                  — show Qwen brain + memory adapter status
            qwen status           — same as above
            qwen memory-summary   — compact snapshot of what Niblit currently knows
            qwen audit-kb         — full KB audit (Qwen reviews every fact)
            qwen audit-kb dry     — audit report without applying changes
            qwen clean-kb         — alias for audit-kb (applies changes)
            qwen coach            — Qwen coaching + improvement report
            qwen ask <prompt>     — ask Qwen directly (structural-aware)
        """
        lower = cmd.strip().lower()
        # Strip prefix
        for prefix in ("qwen",):
            if lower.startswith(prefix):
                sub = lower[len(prefix):].strip()
                orig_sub = cmd.strip()[len(prefix):].strip()
                break
        else:
            sub = ""
            orig_sub = ""

        # Resolve local brain
        lb = getattr(self.core, "local_brain", None) if self.core else None
        if lb is None:
            try:
                from modules.local_brain import get_local_brain
                lb = get_local_brain()
            except Exception:
                lb = None

        if sub in ("", "status"):
            if lb is None:
                return "⚠️  Qwen local brain not available (model not loaded)."
            st = lb.status()
            try:
                from modules.qwen_memory_adapter import get_qwen_memory_adapter
                adapter = get_qwen_memory_adapter(local_brain=lb)
                adapter_stats = adapter.get_stats()
                stats_str = (
                    f"  Audits run    : {adapter_stats['audits_run']}\n"
                    f"  Facts reviewed: {adapter_stats['facts_reviewed']}\n"
                    f"  Facts rewritten: {adapter_stats['facts_rewritten']}\n"
                    f"  Facts removed  : {adapter_stats['facts_removed']}\n"
                    f"  Coach runs     : {adapter_stats['coach_runs']}"
                )
            except Exception:
                stats_str = "  Memory adapter: not initialised"
            return (
                "🧠 Qwen Local Copilot\n"
                f"  Model         : {st.get('model_name', '?')}\n"
                f"  Backend       : {st.get('backend_in_use', 'none')}\n"
                f"  Loaded        : {'✅' if st.get('loaded') else '⏳ (lazy)'}\n"
                f"  Context       : {st.get('gguf_n_ctx', '?')} tokens\n"
                f"  Roles         : copilot · manager · coach · trainer\n"
                "\n📊 Memory Adapter Stats:\n" + stats_str
            )

        if sub == "memory-summary":
            if lb is None:
                return "⚠️  Qwen local brain not available."
            try:
                from modules.qwen_memory_adapter import get_qwen_memory_adapter
                adapter = get_qwen_memory_adapter(local_brain=lb)
                return adapter.get_memory_summary(limit=25)
            except Exception as exc:
                return f"[qwen memory-summary] Error: {exc}"

        if sub in ("audit-kb", "clean-kb"):
            if lb is None:
                return "⚠️  Qwen local brain not available — cannot audit KB."
            try:
                from modules.qwen_memory_adapter import get_qwen_memory_adapter
                adapter = get_qwen_memory_adapter(local_brain=lb)
                return adapter.run_memory_audit(max_facts=30, apply_changes=True)
            except Exception as exc:
                return f"[qwen audit-kb] Error: {exc}"

        if sub == "audit-kb dry":
            if lb is None:
                return "⚠️  Qwen local brain not available — cannot audit KB."
            try:
                from modules.qwen_memory_adapter import get_qwen_memory_adapter
                adapter = get_qwen_memory_adapter(local_brain=lb)
                return adapter.run_memory_audit(max_facts=30, apply_changes=False)
            except Exception as exc:
                return f"[qwen audit-kb dry] Error: {exc}"

        if sub == "coach":
            if lb is None:
                return "⚠️  Qwen local brain not available — cannot coach."
            try:
                from modules.qwen_memory_adapter import get_qwen_memory_adapter
                adapter = get_qwen_memory_adapter(local_brain=lb)
                return adapter.coach_niblit()
            except Exception as exc:
                return f"[qwen coach] Error: {exc}"

        if sub.startswith("ask "):
            prompt_text = orig_sub[len("ask "):].strip()
            if not prompt_text:
                return "Usage: qwen ask <your prompt>"
            if lb is None:
                return "⚠️  Qwen local brain not available."
            return lb.ask(prompt_text)

        return (
            "Unknown qwen sub-command. Try:\n"
            "  qwen status         — brain + adapter stats\n"
            "  qwen memory-summary — what Niblit currently knows\n"
            "  qwen audit-kb       — Qwen reviews and fixes all KB facts\n"
            "  qwen audit-kb dry   — audit report (no changes applied)\n"
            "  qwen clean-kb       — alias for audit-kb\n"
            "  qwen coach          — Qwen coaching + improvement report\n"
            "  qwen ask <prompt>   — ask Qwen anything"
        )

    def _handle_llama3(self, cmd: str) -> str:
        """Handle 'llama3 <sub-command>' — Llama 3.2 local copilot, memory manager, and coach.

        Sub-commands::

            llama3                    — show Llama3 brain + memory adapter status
            llama3 status             — same as above
            llama3 memory-summary     — compact snapshot of what Niblit currently knows
            llama3 audit-kb           — full KB audit (Llama3 reviews every fact)
            llama3 audit-kb dry       — audit report without applying changes
            llama3 clean-kb           — alias for audit-kb (applies changes)
            llama3 tool-audit         — KB audit using Llama 3.2 function-calling tools
            llama3 tool-audit dry     — tool-audit dry run (no changes applied)
            llama3 coach              — Llama3 coaching + improvement report
            llama3 ask <prompt>       — ask Llama3 directly (structural-aware)
        """
        lower = cmd.strip().lower()
        for prefix in ("llama3",):
            if lower.startswith(prefix):
                sub = lower[len(prefix):].strip()
                orig_sub = cmd.strip()[len(prefix):].strip()
                break
        else:
            sub = ""
            orig_sub = ""

        # Resolve local brain — prefer the active one; try to ensure llama3 template
        lb = getattr(self.core, "local_brain", None) if self.core else None
        if lb is None:
            try:
                from modules.local_brain import get_local_brain
                lb = get_local_brain()
            except Exception:
                lb = None

        # Warn if the active model is not the llama3 preset
        _llama3_hint = ""
        if lb is not None and hasattr(lb, "status"):
            try:
                tmpl = lb.status().get("gguf_chat_template", "")
                if str(tmpl).lower() != "llama3":
                    _llama3_hint = (
                        "\n⚠️  Active local model is not the llama3 preset. "
                        "Run `llm-provider llama3` or `local-model switch llama3` first."
                    )
            except Exception:
                pass

        if sub in ("", "status"):
            if lb is None:
                return "⚠️  Llama3 local brain not available (model not loaded)."
            st = lb.status()
            try:
                from modules.llama3_memory_adapter import get_llama3_memory_adapter
                adapter = get_llama3_memory_adapter(local_brain=lb)
                adapter_stats = adapter.get_stats()
                stats_str = (
                    f"  Audits run    : {adapter_stats['audits_run']}\n"
                    f"  Tool audits   : {adapter_stats['tool_audits_run']}\n"
                    f"  Facts reviewed: {adapter_stats['facts_reviewed']}\n"
                    f"  Facts rewritten: {adapter_stats['facts_rewritten']}\n"
                    f"  Facts removed  : {adapter_stats['facts_removed']}\n"
                    f"  Coach runs     : {adapter_stats['coach_runs']}"
                )
            except Exception:
                stats_str = "  Memory adapter: not initialised"
            return (
                "🦙 Llama3 Local Copilot\n"
                f"  Model         : {st.get('model_name', '?')}\n"
                f"  Backend       : {st.get('backend_in_use', 'none')}\n"
                f"  Loaded        : {'✅' if st.get('loaded') else '⏳ (lazy)'}\n"
                f"  Context       : {st.get('gguf_n_ctx', '?')} tokens\n"
                f"  Template      : {st.get('gguf_chat_template', '?')}\n"
                f"  Roles         : copilot · manager · coach · tool-caller\n"
                "\n📊 Memory Adapter Stats:\n" + stats_str
                + _llama3_hint
            )

        if sub == "memory-summary":
            if lb is None:
                return "⚠️  Llama3 local brain not available."
            try:
                from modules.llama3_memory_adapter import get_llama3_memory_adapter
                adapter = get_llama3_memory_adapter(local_brain=lb)
                return adapter.get_memory_summary(limit=25) + _llama3_hint
            except Exception as exc:
                return f"[llama3 memory-summary] Error: {exc}"

        if sub in ("audit-kb", "clean-kb"):
            if lb is None:
                return "⚠️  Llama3 local brain not available — cannot audit KB."
            try:
                from modules.llama3_memory_adapter import get_llama3_memory_adapter
                adapter = get_llama3_memory_adapter(local_brain=lb)
                return adapter.run_memory_audit(max_facts=30, apply_changes=True) + _llama3_hint
            except Exception as exc:
                return f"[llama3 audit-kb] Error: {exc}"

        if sub == "audit-kb dry":
            if lb is None:
                return "⚠️  Llama3 local brain not available — cannot audit KB."
            try:
                from modules.llama3_memory_adapter import get_llama3_memory_adapter
                adapter = get_llama3_memory_adapter(local_brain=lb)
                return adapter.run_memory_audit(max_facts=30, apply_changes=False) + _llama3_hint
            except Exception as exc:
                return f"[llama3 audit-kb dry] Error: {exc}"

        if sub == "tool-audit":
            if lb is None:
                return "⚠️  Llama3 local brain not available — cannot run tool-audit."
            try:
                from modules.llama3_memory_adapter import get_llama3_memory_adapter
                adapter = get_llama3_memory_adapter(local_brain=lb)
                return adapter.tool_audit(max_facts=20, apply_changes=True) + _llama3_hint
            except Exception as exc:
                return f"[llama3 tool-audit] Error: {exc}"

        if sub == "tool-audit dry":
            if lb is None:
                return "⚠️  Llama3 local brain not available — cannot run tool-audit."
            try:
                from modules.llama3_memory_adapter import get_llama3_memory_adapter
                adapter = get_llama3_memory_adapter(local_brain=lb)
                return adapter.tool_audit(max_facts=20, apply_changes=False) + _llama3_hint
            except Exception as exc:
                return f"[llama3 tool-audit dry] Error: {exc}"

        if sub == "coach":
            if lb is None:
                return "⚠️  Llama3 local brain not available — cannot coach."
            try:
                from modules.llama3_memory_adapter import get_llama3_memory_adapter
                adapter = get_llama3_memory_adapter(local_brain=lb)
                return adapter.coach_niblit() + _llama3_hint
            except Exception as exc:
                return f"[llama3 coach] Error: {exc}"

        if sub.startswith("ask "):
            prompt_text = orig_sub[len("ask "):].strip()
            if not prompt_text:
                return "Usage: llama3 ask <your prompt>"
            if lb is None:
                return "⚠️  Llama3 local brain not available."
            result = lb.ask(prompt_text)
            return result + _llama3_hint if _llama3_hint else result

        return (
            "Unknown llama3 sub-command. Try:\n"
            "  llama3 status           — brain + adapter stats\n"
            "  llama3 memory-summary   — what Niblit currently knows\n"
            "  llama3 audit-kb         — Llama3 reviews and fixes all KB facts\n"
            "  llama3 audit-kb dry     — audit report (no changes applied)\n"
            "  llama3 clean-kb         — alias for audit-kb\n"
            "  llama3 tool-audit       — KB audit via Llama 3.2 function-calling\n"
            "  llama3 tool-audit dry   — tool-audit dry run\n"
            "  llama3 coach            — Llama3 coaching + improvement report\n"
            "  llama3 ask <prompt>     — ask Llama3 anything"
        )

    def _handle_local_model(self, cmd: str) -> str:
        """Handle 'local-model' commands — switch between local model presets.

        Sub-commands::

            local-model                       — current model status
            local-model status                — same as above
            local-model list                  — list available presets
            local-model switch <preset>       — swap to a different model (qwen | llama3)
        """
        lower = cmd.strip().lower()
        if lower.startswith("local-model"):
            sub = lower[len("local-model"):].strip()
        else:
            sub = ""

        try:
            from modules.local_brain import (
                _LOCAL_MODEL_PRESETS,
                get_local_brain,
                swap_local_brain,
            )
        except Exception as exc:
            return f"⚠️  local_brain module unavailable: {exc}"

        if sub in ("", "status"):
            lb = getattr(self.core, "local_brain", None) if self.core else None
            if lb is None:
                try:
                    lb = get_local_brain()
                except Exception:
                    return "⚠️  No local brain loaded."
            st = lb.status()
            return (
                "🤖 Local Model Status\n"
                f"  Active model  : {st.get('model_name', '?')}\n"
                f"  Chat template : {st.get('gguf_chat_template', '?')}\n"
                f"  Backend       : {st.get('backend_in_use', 'none')}\n"
                f"  Loaded        : {'✅' if st.get('loaded') else '⏳ (lazy)'}\n"
                f"  Context       : {st.get('gguf_n_ctx', '?')} tokens\n"
                "  Tip: 'local-model switch llama3' to switch to Llama 3.2 1B"
            )

        if sub == "list":
            lines = ["Available local model presets:"]
            for name, cfg in _LOCAL_MODEL_PRESETS.items():
                lines.append(f"  {name:<10} — {cfg['description']}  (path: {cfg['model_path']})")
            lines.append("\nUsage: local-model switch <preset>")
            return "\n".join(lines)

        if sub.startswith("switch "):
            preset = sub[len("switch "):].strip()
            if not preset:
                return "Usage: local-model switch <preset>"
            try:
                new_lb = swap_local_brain(preset)
                # Wire the new instance into core if available
                if self.core is not None:
                    self.core.local_brain = new_lb
                    brain = getattr(self.core, "brain", None)
                    if brain is not None:
                        brain.local_brain = new_lb
                    # Re-wire BrainRouter if present
                    try:
                        from modules.brain_router import get_brain_router
                        br = get_brain_router()
                        br.local_brain = new_lb
                    except Exception:
                        pass
                    try:
                        from modules.llm_provider_manager import get_llm_provider_manager
                        mgr = get_llm_provider_manager()
                        mgr.wire(local_brain=new_lb)
                    except (ImportError, AttributeError) as exc:
                        log.debug("[LocalModel] LLMProviderManager local_brain wire skipped: %s", exc)
                    except Exception as exc:
                        log.exception("[LocalModel] Unexpected local_brain wire error: %s", exc)
                st = new_lb.status()
                return (
                    f"🔄 Switched to preset '{preset}'\n"
                    f"  Model path    : {st.get('model_name', '?')}\n"
                    f"  Chat template : {st.get('gguf_chat_template', '?')}\n"
                    "  ⚠️  If using HTTP backend, restart llama-server with the new model first.\n"
                    "  Then run: local-model status"
                )
            except ValueError as exc:
                return f"❌ {exc}"

        return (
            "Unknown local-model sub-command. Try:\n"
            "  local-model status       — current model\n"
            "  local-model list         — available presets\n"
            "  local-model switch qwen  — switch to Qwen 2.5 0.5B\n"
            "  local-model switch llama3 — switch to Llama 3.2 1B"
        )

    def _handle_backend(self, cmd: str) -> str:
        """Handle 'backend' commands — toggle the active llama-server URL at runtime.

        Sub-commands::

            backend                    — show current backend URL and status
            backend status             — same as above
            backend local              — switch to http://127.0.0.1:8080
            backend cloud              — switch to the configured cloud server URL
            backend set <url>          — switch to any custom URL
            backend list               — list all named backends
        """
        lower = cmd.strip().lower()
        sub = lower[len("backend"):].strip() if lower.startswith("backend") else ""

        # Import helpers (lazy — keeps boot fast)
        try:
            from modules.local_brain import (
                set_backend_url,
                get_backend_info,
                _NAMED_BACKENDS,
            )
            _lb_ok = True
        except Exception as _e:
            _lb_ok = False
            _lb_err = str(_e)

        try:
            from niblit_brain import set_cloud_brain_url
            _cb_ok = True
        except Exception:
            _cb_ok = False

        # ── status ──────────────────────────────────────────────────────────
        if sub in ("", "status"):
            if not _lb_ok:
                return f"⚠️  local_brain module unavailable: {_lb_err}"
            info = get_backend_info()
            lines = [
                "🔌 Backend Server Status",
                f"  Active URL : {info['url']}",
                f"  Mode       : {info['backend']}",
                f"  Named URLs : {info['named_backends']}",
                "",
                "  backend local    — switch to 127.0.0.1:8080",
                "  backend cloud    — switch to cloud server",
                "  backend set <url> — use any custom URL",
            ]
            return "\n".join(lines)

        # ── list ─────────────────────────────────────────────────────────────
        if sub == "list":
            if not _lb_ok:
                return f"⚠️  local_brain module unavailable: {_lb_err}"
            lines = ["Named backends:"]
            for name, url in _NAMED_BACKENDS.items():
                lines.append(f"  {name:<10} → {url}")
            lines.append("\nUsage: backend <local|cloud|set <url>>")
            return "\n".join(lines)

        # ── switch to named backend ──────────────────────────────────────────
        if sub in ("local", "cloud"):
            if not _lb_ok:
                return f"⚠️  local_brain module unavailable: {_lb_err}"
            target_url = _NAMED_BACKENDS.get(sub, "")
            if not target_url:
                return f"❌ Named backend '{sub}' has no configured URL."
            try:
                set_backend_url(target_url)
                if _cb_ok:
                    set_cloud_brain_url(target_url)
                return (
                    f"🔄 Backend switched to '{sub}'\n"
                    f"  URL: {target_url}\n"
                    "  ⚠️  Ensure llama-server is running at this address."
                )
            except Exception as exc:
                return f"❌ Backend switch failed: {exc}"

        # ── set <url> ────────────────────────────────────────────────────────
        if sub.startswith("set "):
            custom_url = cmd.strip()[len("backend set"):].strip()
            if not custom_url:
                return "Usage: backend set <url>"
            if not _lb_ok:
                return f"⚠️  local_brain module unavailable: {_lb_err}"
            try:
                set_backend_url(custom_url)
                if _cb_ok:
                    set_cloud_brain_url(custom_url)
                return (
                    f"🔄 Backend URL set to '{custom_url}'\n"
                    "  ⚠️  Ensure llama-server is running at this address."
                )
            except Exception as exc:
                return f"❌ backend set failed: {exc}"

        return (
            "Unknown backend sub-command. Try:\n"
            "  backend status     — show current URL\n"
            "  backend local      — switch to http://127.0.0.1:8080\n"
            "  backend cloud      — switch to cloud server URL\n"
            "  backend set <url>  — switch to any URL\n"
            "  backend list       — list named backends"
        )

    def _handle_heal_kb(self, cmd: str) -> str:
        """Handle 'heal kb' commands — AI-driven KB health repair using tool calling.

        Requires the HTTP backend with a function-calling capable model
        (e.g. Llama 3.2 1B Instruct).

        Sub-commands::

            heal kb                    — scan KB and plan repairs (no changes)
            heal kb run                — scan, plan, and execute non-destructive repairs
            heal kb confirm <key>      — delete a previously flagged corrupt fact
            heal kb complete <key>     — complete a partial SLSA artifact for <key>

        Deletions always require explicit confirmation via 'heal kb confirm <key>'.
        """
        import json as _json

        lower = cmd.strip().lower()
        for prefix in ("heal kb", "heal-kb"):
            if lower.startswith(prefix):
                sub = lower[len(prefix):].strip()
                orig_sub = cmd.strip()[len(prefix):].strip()
                break
        else:
            sub = ""
            orig_sub = ""

        # Resolve brain and executor
        lb = getattr(self.core, "local_brain", None) if self.core else None
        if lb is None:
            try:
                from modules.local_brain import get_local_brain
                lb = get_local_brain()
            except Exception:
                return "⚠️  Local brain not available."

        try:
            from modules.kb_tool_executor import KBToolExecutor
            from modules.local_brain import NIBLIT_KB_TOOLS
        except Exception as exc:
            return f"⚠️  KB tool executor unavailable: {exc}"

        executor = KBToolExecutor(
            knowledge_db=getattr(self.core, "knowledge_db", None) if self.core else None,
            local_brain=lb,
        )

        # ── confirm delete ────────────────────────────────────────────────────
        if sub.startswith("confirm "):
            key = orig_sub[len("confirm "):].strip()
            if not key:
                return "Usage: heal kb confirm <key>"
            result = executor.delete_kb_fact(key, confirm_fn=lambda k: True)  # noqa: ARG005
            if result.get("deleted"):
                return f"🗑️  Deleted KB fact: {key}"
            return f"⚠️  Could not delete '{key}': {result.get('reason', 'unknown')}"

        # ── complete a specific artifact ──────────────────────────────────────
        if sub.startswith("complete "):
            key = orig_sub[len("complete "):].strip()
            if not key:
                return "Usage: heal kb complete <key>"
            result = executor.complete_slsa_artifact(key)
            if result.get("completed"):
                snippet = str(result.get("value", ""))[:200]
                return f"✅ Completed SLSA artifact for '{key}':\n{snippet}"
            return f"⚠️  Could not complete '{key}': {result.get('reason', 'unknown')}"

        # ── survey + optional execute ─────────────────────────────────────────
        execute = (sub == "run")

        system_prompt = (
            "You are Niblit's KB healer. Your job is to audit the knowledge base and:\n"
            "1. List all facts using list_kb_facts.\n"
            "2. For any fact with empty, corrupt, or very short value, call delete_kb_fact.\n"
            "3. For any fact tagged 'slsa' with incomplete content, call complete_slsa_artifact.\n"
            "Report what you find and what actions you take. Be concise."
        )
        user_prompt = "Audit the knowledge base. Identify corrupt entries and incomplete SLSA artifacts. Then fix them."

        if not lb.is_available():
            lb.ensure_loaded()

        if lb._backend_in_use != "http":
            return (
                "⚠️  heal kb requires the HTTP backend with a function-calling model.\n"
                "  Start llama-server with Llama 3.2 1B and set NIBLIT_GGUF_BACKEND=http.\n"
                f"  Current backend: {lb._backend_in_use or 'none'}"
            )

        text, tool_calls = lb.generate_with_tools(
            user_prompt,
            system_prompt=system_prompt,
            tools=NIBLIT_KB_TOOLS,
        )

        if not tool_calls and not text:
            return "⚠️  Model returned no response. Is llama-server running?"

        lines = []
        if text:
            lines.append(f"🧠 Model analysis:\n{text}\n")

        if not tool_calls:
            lines.append("ℹ️  No tool calls requested. KB appears healthy or model needs retry.")
            return "\n".join(lines)

        lines.append(f"📋 Tool calls planned ({len(tool_calls)}):")
        for tc in tool_calls:
            fn = tc.get("function", {})
            try:
                args = _json.loads(fn.get("arguments", "{}"))
            except Exception:
                args = {}
            lines.append(f"  • {fn.get('name', '?')}({_json.dumps(args)})")

        if not execute:
            # Separate delete calls for explicit confirmation
            delete_keys = [
                _json.loads(tc["function"].get("arguments", "{}")).get("key", "")
                for tc in tool_calls
                if tc.get("function", {}).get("name") == "delete_kb_fact"
            ]
            if delete_keys:
                lines.append("\n⚠️  Deletions require confirmation:")
                for k in delete_keys:
                    lines.append(f"    heal kb confirm {k}")
            lines.append("\nRun 'heal kb run' to execute non-destructive repairs.")
            return "\n".join(lines)

        # Execute — skip deletions (those need explicit confirm)
        safe_calls = [
            tc for tc in tool_calls
            if tc.get("function", {}).get("name") != "delete_kb_fact"
        ]
        delete_calls = [
            tc for tc in tool_calls
            if tc.get("function", {}).get("name") == "delete_kb_fact"
        ]

        results = executor.execute_tool_calls(safe_calls, confirm_fn=None)
        lines.append("\n✅ Executed (non-destructive):")
        for r in results:
            lines.append(f"  • {r['tool']}: {_json.dumps(r.get('result', r.get('error', '?')))[:120]}")

        if delete_calls:
            lines.append("\n⚠️  Deletions require explicit confirmation:")
            for tc in delete_calls:
                try:
                    key = _json.loads(tc["function"].get("arguments", "{}")).get("key", "?")
                except Exception:
                    key = "?"
                lines.append(f"    heal kb confirm {key}")

        return "\n".join(lines)

    def _handle_self_monitor(self, text: str) -> str:
        """Handle 'self-monitor <sub>' commands."""
        sub = text[len("self-monitor"):].strip()
        sm = getattr(self.core, "self_monitor", None)
        if sm is None:
            return "SelfMonitor is not available."
        if not sub or sub == "status":
            return sm.cli_report()
        if sub == "trends":
            trends = sm.get_trends()
            if not trends:
                return "No events recorded yet."
            lines = []
            for ev in trends[-10:]:
                lines.append(f"[{ev.get('event_type','?')}] {ev.get('description','')[:80]} ({ev.get('outcome','?')})")
            return "\n".join(lines)
        if sub == "recommendations":
            recs = sm.get_recommendations()
            if not recs:
                return "No recommendations at this time."
            return "\n".join(f"• {r}" for r in recs)
        if sub == "summary":
            import json
            return json.dumps(sm.get_experience_summary(), indent=2)
        return f"Unknown self-monitor command: {sub}\nUsage: self-monitor [status|trends|recommendations|summary]"

    def _handle_tools(self, cmd: str) -> str:
        """Handle 'tools <sub>' — introspect and test the Niblit AI tool suite.

        Sub-commands::

            tools                   — list all available AI-callable tools
            tools list              — same
            tools status            — show how many tools are defined + executor health
            tools run <tool> [args] — invoke a tool manually for testing
                                      (args as JSON object string)
            tools prompt            — print the tool-calling system prompt

        Examples::

            tools list
            tools run niblit_status
            tools run niblit_exec {"command": "brain status"}
            tools run search_memory {"query": "python", "limit": 5}
        """
        import json as _json

        lower = cmd.strip().lower()
        if lower.startswith("tools"):
            sub = lower[len("tools"):].strip()
            orig_sub = cmd.strip()[len("tools"):].strip()
        else:
            sub = ""
            orig_sub = ""

        try:
            from modules.local_brain import (
                NIBLIT_ALL_TOOLS, NIBLIT_KB_TOOLS, NIBLIT_SLIM_TOOLS,
                _TOOL_CALL_SYSTEM_PROMPT, _SLIM_SYSTEM_PROMPT,
            )
            from modules.niblit_tool_executor import NiblitToolExecutor
        except Exception as exc:
            return f"⚠️  Tool suite unavailable: {exc}"

        # ── list ──────────────────────────────────────────────────────────────
        if sub in ("", "list"):
            categories = {
                "System":    ["niblit_status", "niblit_exec", "niblit_list_commands"],
                "Brain/LLM": ["set_brain_mode", "toggle_llm"],
                "Model":     ["switch_local_model", "local_model_status"],
                "Memory/KB": [
                    "list_kb_facts", "read_kb_fact", "delete_kb_fact",
                    "complete_slsa_artifact", "search_memory", "store_kb_fact",
                ],
                "Learning":  ["self_research", "self_teach", "reflect"],
                "Code":      ["run_code", "fix_code"],
                "ALE":       ["ale_status", "autonomous_learn"],
                "Healing":   ["run_selfheal"],
                "Awareness": ["niblit_structure"],
            }
            all_names = {t["function"]["name"] for t in NIBLIT_ALL_TOOLS}
            lines = [f"🔧 Niblit AI Tools ({len(NIBLIT_ALL_TOOLS)} total)\n"]
            for cat, names in categories.items():
                registered = [n for n in names if n in all_names]
                lines.append(f"  {cat}:")
                for n in registered:
                    # Find description
                    desc = next(
                        (t["function"]["description"][:60] for t in NIBLIT_ALL_TOOLS
                         if t["function"]["name"] == n),
                        "",
                    )
                    lines.append(f"    • {n:<30} {desc}…")
            lines.append("\nUsage: tools run <tool_name> [JSON args]")
            return "\n".join(lines)

        # ── status ────────────────────────────────────────────────────────────
        if sub == "status":
            executor = NiblitToolExecutor(
                core=self.core,
                knowledge_db=getattr(self.core, "knowledge_db", None) if self.core else None,
            )
            lb = getattr(self.core, "local_brain", None) if self.core else None
            backend = getattr(lb, "_backend_in_use", "unknown") if lb else "not loaded"
            has_tool_calling = backend == "http"
            return (
                f"🔧 Tool Suite Status\n"
                f"  Slim tools (1B)  : {len(NIBLIT_SLIM_TOOLS)} (niblit_structural_info + niblit_run_command)\n"
                f"  Full tools (8B+) : {len(NIBLIT_ALL_TOOLS)}\n"
                f"  KB tools         : {len(NIBLIT_KB_TOOLS)}\n"
                f"  Local backend    : {backend}\n"
                f"  Tool calling     : {'✅ available (HTTP)' if has_tool_calling else '⚠️  HTTP backend required'}\n"
                f"  Executor         : NiblitToolExecutor ({'core wired' if self.core else 'no core'})\n"
                "  Use: NIBLIT_SLIM_TOOLS for Llama 1B, NIBLIT_ALL_TOOLS for 8B+\n"
                "  Tip: 'tools run niblit_structural_info' to test slim mapping"
            )

        # ── prompt ────────────────────────────────────────────────────────────
        if sub == "prompt":
            return f"Tool-calling system prompt ({len(_TOOL_CALL_SYSTEM_PROMPT)} chars):\n\n{_TOOL_CALL_SYSTEM_PROMPT}"

        if sub == "slim-prompt":
            return f"Slim system prompt for Llama 1B ({len(_SLIM_SYSTEM_PROMPT)} chars):\n\n{_SLIM_SYSTEM_PROMPT}"

        # ── run <tool_name> [JSON] ─────────────────────────────────────────────
        if sub.startswith("run "):
            rest = orig_sub[len("run "):].strip()
            parts = rest.split(None, 1)
            tool_name = parts[0]
            args_str = parts[1] if len(parts) > 1 else "{}"
            try:
                tool_args = _json.loads(args_str)
            except _json.JSONDecodeError as exc:
                return f"❌ Invalid JSON args: {exc}\nUsage: tools run <name> {{\"key\": \"value\"}}"

            executor = NiblitToolExecutor(
                core=self.core,
                knowledge_db=getattr(self.core, "knowledge_db", None) if self.core else None,
                local_brain=getattr(self.core, "local_brain", None) if self.core else None,
            )
            # Route slim tools through execute_slim_tool_calls for correctness
            slim_names = {t["function"]["name"] for t in NIBLIT_SLIM_TOOLS}
            if tool_name in slim_names:
                fake_calls = [{"function": {"name": tool_name, "arguments": _json.dumps(tool_args)}}]
                slim_results = executor.execute_slim_tool_calls(fake_calls)
                entry = slim_results[0] if slim_results else {}
                if "error" in entry:
                    return f"❌ {tool_name}: {entry['error']}"
                return f"✅ {tool_name}:\n{_json.dumps(entry.get('result', {}), indent=2, ensure_ascii=False)[:800]}"
            try:
                result = executor._dispatch(tool_name, tool_args)
                return f"✅ {tool_name}:\n{_json.dumps(result, indent=2, ensure_ascii=False)[:800]}"
            except Exception as exc:
                return f"❌ {tool_name} failed: {exc}"

        return (
            "Unknown tools sub-command. Try:\n"
            "  tools list              — all available tools\n"
            "  tools status            — tool suite health + slim vs full mode\n"
            "  tools prompt            — full system prompt (8B+)\n"
            "  tools slim-prompt       — slim system prompt (Llama 1B)\n"
            "  tools run <name>        — invoke tool (no args)\n"
            '  tools run <name> {...}  — invoke tool with JSON args'
        )

    def _handle_knowledge(self, cmd: str) -> str:
        """Handle 'knowledge <topic>' — query the Tiered Knowledge System.

        Usage::

            knowledge transformers          # recall stored facts for a topic
            knowledge status                # show current tier and confidence
            knowledge report                # full tier-by-tier report

            kb think <topic>                # synthesise what Niblit knows
            kb health [topic]               # knowledge health & coverage
            kb contradictions [topic]       # surface conflicting facts
            kb prune                        # decay stale-confidence facts
            kb consolidate                  # deduplicate same-key facts
            kb consolidate dry              # preview deduplication only
        """
        sub = cmd.strip()
        lower_sub = sub.lower()

        # ── NEW: KB smart-recall sub-commands ─────────────────────────────────
        db = getattr(self.core, "db", None)

        # kb think <topic>
        if lower_sub.startswith("kb think ") or lower_sub.startswith("think about "):
            topic = sub.split(None, 2)[-1].strip()
            if not db:
                return "[KB] Core DB not available"
            try:
                return db.think_about(topic)
            except Exception as exc:
                return f"[KB think error: {exc}]"

        # kb health [topic]
        if lower_sub.startswith("kb health"):
            topic = sub[len("kb health"):].strip()
            if not db:
                return "[KB] Core DB not available"
            try:
                h = db.knowledge_health(topic)
                verdict = h.get("verdict", "unknown")
                icon = {"strong": "✅", "moderate": "🟡", "sparse": "🔶", "unknown": "❓"}.get(verdict, "ℹ️")
                lines = [
                    f"{icon} Knowledge health{f' for «{topic}»' if topic else ''}:",
                    f"  Facts found      : {h.get('fact_count', 0)}",
                    f"  Avg confidence   : {h.get('avg_confidence', 0):.0%}",
                    f"  Freshness        : {h.get('freshness', 0):.0%}",
                    f"  Coverage score   : {h.get('coverage_score', 0):.0%}",
                    f"  Verdict          : {verdict.upper()}",
                ]
                if verdict in ("sparse", "unknown"):
                    lines.append(f"  Tip: run 'self-teach {topic or 'topic'}' to learn more.")
                return "\n".join(lines)
            except Exception as exc:
                return f"[KB health error: {exc}]"

        # kb contradictions [topic]
        if lower_sub.startswith("kb contradict"):
            _sub_parts = sub.split(None, 2)
            topic = _sub_parts[-1].strip() if len(_sub_parts) > 2 else ""
            if not db:
                return "[KB] Core DB not available"
            try:
                from modules.knowledge_recall import SmartRecall
                conflicts = SmartRecall(db).find_contradictions(topic, max_pairs=5)
                if not conflicts:
                    return (
                        f"✅ No contradictions found"
                        + (f" for «{topic}»" if topic else "")
                        + "."
                    )
                lines = [
                    f"⚠️  {len(conflicts)} potential contradiction(s)"
                    + (f" for «{topic}»" if topic else "") + ":"
                ]
                for fa, fb, score in conflicts:
                    lines.append(
                        f"  • [{fa.get('key','?')[:50]}]"
                        f" ↔ [{fb.get('key','?')[:50]}]"
                        f"  conflict={score:.2f}"
                    )
                return "\n".join(lines)
            except Exception as exc:
                return f"[KB contradictions error: {exc}]"

        # kb prune  — decay stale confidence
        if lower_sub.strip() in ("kb prune",):
            if not db:
                return "[KB] Core DB not available"
            try:
                n = db.decay_stale_confidence()
                return f"✅ Confidence decay applied to {n} stale fact(s)."
            except Exception as exc:
                return f"[KB prune error: {exc}]"

        # kb consolidate [dry]
        if lower_sub.startswith("kb consolidate"):
            dry = "dry" in lower_sub
            if not db:
                return "[KB] Core DB not available"
            try:
                report = db.consolidate_facts(dry_run=dry)
                mode = "DRY RUN" if dry else "applied"
                return (
                    f"{'🔍' if dry else '✅'} KB consolidate ({mode}):\n"
                    f"  Duplicate groups  : {report.get('duplicate_groups', 0)}\n"
                    f"  Facts merged      : {report.get('facts_merged', 0)}\n"
                    f"  Facts pruned      : {report.get('facts_pruned', 0)}"
                )
            except Exception as exc:
                return f"[KB consolidate error: {exc}]"

        # ── Original TKS routing ───────────────────────────────────────────────
        sub = cmd[len("knowledge"):].strip() if lower_sub.startswith("knowledge") else sub

        ale = getattr(self.core, "autonomous_engine", None)
        tks = getattr(ale, "tiered_knowledge", None) if ale else None

        if tks is None:
            # Try to import the singleton directly as fallback
            try:
                from modules.tiered_knowledge_system import get_tiered_knowledge_system
                tks = get_tiered_knowledge_system()
            except Exception:
                pass

        if not sub or sub == "status":
            if tks is None:
                return "Tiered Knowledge System is not available."
            return f"📚 {tks.status_summary()}"

        if sub == "report":
            if tks is None:
                return "Tiered Knowledge System is not available."
            report = tks.full_report()
            lines = [f"📊 Knowledge tier report — current tier: {report.get('current_tier', '?')}"]
            for tier_name, info in report.get("tiers", {}).items():
                conf = info.get("confidence", 0)
                total = info.get("topics_total", 0)
                covered = info.get("topics_covered", 0)
                bar_filled = int(conf * 20)
                bar = "█" * bar_filled + "░" * (20 - bar_filled)
                lines.append(f"  {tier_name:<16} [{bar}] {conf:.0%} ({covered}/{total} topics)")
            return "\n".join(lines)

        # Treat remaining text as a topic name — recall stored KB facts
        if tks is None:
            return "Tiered Knowledge System is not available — cannot recall topic facts."
        result = tks.recall_knowledge(sub)
        if result:
            lines = [f"📖 What Niblit knows about '{sub}':"]
            for i, part in enumerate(result.splitlines(), 1):
                lines.append(f"  {i}. {part}")
            return "\n".join(lines)
        return (
            f"No stored facts for '{sub}' yet.\n"
            f"Run 'self-teach {sub}' or wait for the autonomous learning engine "
            f"to research this topic."
        )


    def _handle_graph_rag(self, cmd: str) -> str:
        """Handle 'graph-rag <sub>' commands — 3-Tiered Graph-RAG pipeline.

        Usage::

            graph-rag status
                Show fact/stat counts for all three tiers.

            graph-rag query <question>
                Query all tiers and display the assembled tiered context.

            graph-rag add-fact <subject> | <predicate> | <object> | <context>
                Add a Priority-1 absolute fact quad (pipe-separated).
                Example: graph-rag add-fact LeBron James | plays_for | Ottawa Beavers | NBA_2023

            graph-rag add-stat <subject> | <predicate> | <object> | <context>
                Add a Priority-2 background statistic quad (pipe-separated).
                Example: graph-rag add-stat LeBron James | avg_points | 28.9 | NBA_2023_stats

            graph-rag list-facts
                List all stored Priority-1 quads.

            graph-rag list-stats
                List all stored Priority-2 quads.
        """
        # Normalise prefix — accept both "graph-rag" and "graph_rag"
        _lower = cmd.lower()
        if _lower.startswith("graph_rag"):
            sub = cmd[len("graph_rag"):].strip()
        else:
            sub = cmd[len("graph-rag"):].strip()

        try:
            from modules.graph_rag import get_graph_rag_pipeline
            grp = get_graph_rag_pipeline()
        except Exception as _e:
            return f"Graph-RAG module unavailable: {_e}"

        if not sub or sub == "status":
            return f"📊 {grp.status_summary()}"

        if sub.startswith("query "):
            question = sub[len("query "):].strip()
            if not question:
                return "Usage: graph-rag query <question>"
            result = grp.query(question, top_k=5)
            stats = result.get("retrieval_stats", {})
            lines = [
                f"🔍 Graph-RAG query: '{question}'",
                f"   Entities found : {', '.join(result.get('entities', [])) or 'none'}",
                f"   Tier-1 hits    : {stats.get('tier1', 0)}",
                f"   Tier-2 hits    : {stats.get('tier2', 0)}",
                f"   Tier-3 docs    : {stats.get('tier3', 0)}",
                "",
                result.get("context", "(no context)"),
            ]
            return "\n".join(lines)

        if sub.startswith("add-fact ") or sub.startswith("add-stat "):
            is_fact = sub.startswith("add-fact ")
            parts_str = sub[len("add-fact "):].strip() if is_fact else sub[len("add-stat "):].strip()
            parts = [p.strip() for p in parts_str.split("|")]
            if len(parts) < 3:
                kind = "add-fact" if is_fact else "add-stat"
                return (
                    f"Usage: graph-rag {kind} <subject> | <predicate> | <object> [| <context>]\n"
                    f"Example: graph-rag {kind} LeBron James | plays_for | Ottawa Beavers | NBA_2023"
                )
            subject, predicate, obj = parts[0], parts[1], parts[2]
            context_val = parts[3] if len(parts) >= 4 else ""
            if is_fact:
                grp.add_fact(subject, predicate, obj, context_val)
                tier_label = "Priority-1 (absolute fact)"
            else:
                grp.add_stat(subject, predicate, obj, context_val)
                tier_label = "Priority-2 (background stat)"
            ctx_display = f" [{context_val}]" if context_val else ""
            return (
                f"✅ {tier_label} quad added:\n"
                f"   {subject}  —[{predicate}]→  {obj}{ctx_display}"
            )

        if sub == "list-facts":
            quads = grp.get_facts()
            if not quads:
                return "No Priority-1 facts stored yet."
            lines = ["📋 Priority-1 (absolute facts):"]
            for i, (s, p, o, c) in enumerate(quads[:50], 1):
                ctx = f" [{c}]" if c else ""
                lines.append(f"  {i:3}. {s}  —[{p}]→  {o}{ctx}")
            if len(quads) > 50:
                lines.append(f"  … and {len(quads) - 50} more")
            return "\n".join(lines)

        if sub == "list-stats":
            quads = grp.get_stats()
            if not quads:
                return "No Priority-2 stats stored yet."
            lines = ["📋 Priority-2 (background stats):"]
            for i, (s, p, o, c) in enumerate(quads[:50], 1):
                ctx = f" [{c}]" if c else ""
                lines.append(f"  {i:3}. {s}  —[{p}]→  {o}{ctx}")
            if len(quads) > 50:
                lines.append(f"  … and {len(quads) - 50} more")
            return "\n".join(lines)

        return (
            "Graph-RAG commands:\n"
            "  graph-rag status                         — tier summary\n"
            "  graph-rag query <question>               — query all tiers\n"
            "  graph-rag add-fact <s> | <p> | <o> [|<c>] — add Priority-1 fact\n"
            "  graph-rag add-stat <s> | <p> | <o> [|<c>] — add Priority-2 stat\n"
            "  graph-rag list-facts                     — list Priority-1 quads\n"
            "  graph-rag list-stats                     — list Priority-2 quads"
        )

    def _handle_chat(self, cmd: str) -> str:
        """Handle 'chat <sub>' commands — conversational chat completions engine.

        The engine combines:
          - 3-Tiered Graph-RAG (deterministic knowledge retrieval)
          - LLMChatMemory (persistent multi-turn conversation history)
          - LLMProviderManager (HF → Anthropic LLM routing)

        Usage::

            chat status
                Show engine status (LLM availability, history count, tier counts).

            chat <question>
                Answer *question* using all knowledge tiers + conversation history.
                Example: chat What is retrieval-augmented generation?

            chat history [N]
                Show the last N conversation turns (default 10).

            chat clear
                Clear all stored conversation history.

            chat bridge-status
                Show GraphRAGBridge synchronisation status.
        """
        sub = cmd[len("chat"):].strip()

        try:
            from modules.chat_completions import get_chat_completions
            cc = get_chat_completions()
        except Exception as _e:
            return f"ChatCompletions module unavailable: {_e}"

        if not sub or sub == "status":
            return f"💬 {cc.status_summary()}"

        if sub == "clear":
            cc.clear_history()
            return "💬 Conversation history cleared."

        if sub.startswith("history"):
            parts = sub.split()
            try:
                n = int(parts[1]) if len(parts) > 1 else 10
            except ValueError:
                n = 10
            messages = cc.chat_history(limit=n)
            if not messages:
                return "💬 No conversation history yet."
            lines = ["💬 Conversation history:"]
            for m in messages:
                role_icon = "👤" if m.get("role") == "user" else "🤖"
                content = m.get("content", "")[:120]
                lines.append(f"  {role_icon} {content}")
            return "\n".join(lines)

        if sub == "bridge-status":
            try:
                from modules.graph_rag_bridge import get_graph_rag_bridge
                bridge = get_graph_rag_bridge()
                return f"🔗 {bridge.status_summary()}"
            except Exception as _e:
                return f"GraphRAGBridge unavailable: {_e}"

        # Free-text chat question
        if not sub:
            return (
                "Chat commands:\n"
                "  chat <question>       — ask anything (uses all knowledge tiers)\n"
                "  chat status           — engine status\n"
                "  chat history [N]      — show last N turns\n"
                "  chat clear            — clear history\n"
                "  chat bridge-status    — KB→Graph sync status"
            )

        result = cc.complete(sub, persist=True)
        lines = [
            f"💬 {result.response}",
        ]
        if result.sources:
            lines.append(f"\n   Sources: {' | '.join(result.sources)}")
        lines.append(f"   [{result.tier_used} | {result.latency_ms:.0f}ms]")
        return "\n".join(lines)

    def _handle_study(self, cmd: str) -> str:
        """Handle 'study <sub>' commands — academic study sessions.

        Usage::

            study status
                Show progress across all subjects.

            study subjects
                List all available academic subjects.

            study topics <subject>
                List all topics within *subject* (e.g. 'study topics mathematics').

            study <subject>
                Study the next batch of unstudied topics in *subject*.
                Example: study language
                         study mathematics
                         study science

            study topic <topic name>
                Study a specific named topic.
                Example: study topic Nouns and Pronouns

            study seed
                Re-seed all subject facts into the knowledge pipeline.

            study ask <question>
                Ask a factual question using the academic knowledge base only.
        """
        sub = cmd[len("study"):].strip()

        try:
            from modules.academic_study_module import get_academic_study_module
            asm = get_academic_study_module(
                knowledge_db=(
                    getattr(self.core, "knowledge_db", None)
                    or getattr(self.core, "memory", None)
                ) if self.core else None,
            )
        except Exception as _e:
            return f"AcademicStudyModule unavailable: {_e}"

        if not sub or sub == "status":
            s = asm.status()
            lines = [f"📚 {asm.status_summary()}\n"]
            for slug, pct in s["subject_progress"].items():
                subj = asm.subjects.get(slug)
                name = subj.name if subj else slug
                lines.append(f"  {pct:>4}  {name}")
            return "\n".join(lines)

        if sub == "subjects":
            lines = ["📚 **Academic Subjects:**\n"]
            for slug, subj in asm.subjects.items():
                done = sum(1 for t in subj.topics if t.studied)
                total = len(subj.topics)
                lines.append(f"  • **{subj.name}** (`{slug}`) — {done}/{total} topics")
            lines.append(
                "\nUse 'study <slug>' to study a subject or 'study topics <slug>' to list topics."
            )
            return "\n".join(lines)

        if sub.startswith("topics "):
            slug = sub[len("topics "):].strip().lower()
            return asm.topics_for_subject(slug)

        if sub.startswith("topic "):
            topic_name = sub[len("topic "):].strip()
            researcher = getattr(self.core, "researcher", None) if self.core else None
            return asm.study_topic(topic_name, researcher=researcher)

        if sub == "seed":
            n = asm.seed_knowledge_pipeline(background=False)
            return f"📚 Knowledge pipeline seeded: {n} facts inserted."

        if sub.startswith("ask "):
            question = sub[len("ask "):].strip()
            answer = asm.answer_question(question)
            if answer:
                return f"📚 {answer}"
            return (
                f"📚 I don't have a stored answer for '{question}' yet. "
                "Try 'self-research <topic>' to learn about it first."
            )

        # Treat sub as a subject slug or name
        slug = sub.strip().lower().replace(" ", "_").replace("&", "").replace("  ", "_")
        # Try direct slug match
        if slug not in asm.subjects:
            # Try partial name match
            slug = next(
                (s for s in asm.subjects if s in slug or slug in s), None
            )
        if not slug:
            return (
                f"Subject '{sub}' not found. "
                "Use 'study subjects' to see available subjects."
            )

        researcher = getattr(self.core, "researcher", None) if self.core else None
        return asm.study_subject(slug, max_topics=5, researcher=researcher)

    def _handle_kernel(self, text: str) -> str:
        """Handle 'kernel <sub>' commands — NiblitKernel cognitive dashboard."""
        sub = text[len("kernel"):].strip()
        k = getattr(self._core, "kernel", None)
        if k is None:
            return "NiblitKernel is not available."
        if not sub or sub == "status":
            return k.cli_report()
        if sub == "health":
            import json
            return json.dumps(k.get_health_report(), indent=2, default=str)
        if sub == "identity":
            import json
            return json.dumps(k.get_self_identity(), indent=2)
        if sub == "world":
            return k.get_world_model_summary()
        if sub == "improvements":
            history = k.get_improvement_history(10)
            if not history:
                return "No improvements recorded yet."
            lines = []
            for item in history:
                ts = item.get("timestamp", "?")
                desc = item.get("description", "")[:80]
                cat = item.get("category", "")
                lines.append(f"[{cat}] {desc} @ {ts}")
            return "\n".join(lines)
        if sub == "propose":
            proposals = k.propose_improvements()
            if not proposals:
                return "No improvement proposals at this time."
            return "\n".join(f"• {p}" for p in proposals)
        if sub == "repair":
            return k.run_self_repair_cycle()
        if sub.startswith("teach "):
            rest = sub[6:].strip()
            if ":" in rest:
                topic, fact = rest.split(":", 1)
                k.update_world_model(topic.strip(), fact.strip())
                return f"World model updated: [{topic.strip()}] = {fact.strip()[:60]}"
            return "Usage: kernel teach <topic>: <fact>"
        return (
            "Usage: kernel [status|health|identity|world|improvements|propose|repair|teach <topic>: <fact>]"
        )

    def _handle_hybrid_qdrant(self, text: str) -> str:
        """Handle 'hybrid-search <query>' commands."""
        sub = text[len("hybrid-search"):].strip()
        hm = getattr(self.core, "hybrid_qdrant", None)
        if hm is None:
            return "HybridQdrantManager is not available."
        if not sub or sub == "status":
            return hm.model_stats()
        if sub.startswith("query "):
            q = sub[6:].strip()
            if not q:
                return "Usage: hybrid-search query <text>"
            try:
                results = hm.query(q, collection="niblit_knowledge")
                if not results:
                    return "No results found."
                lines = []
                for i, r in enumerate(results[:5], 1):
                    score = r.get("score", 0)
                    text_val = r.get("payload", {}).get("_text", "")[:100]
                    lines.append(f"{i}. [{score:.3f}] {text_val}")
                return "\n".join(lines)
            except Exception as e:
                return f"Query error: {e}"
        return f"Unknown hybrid-search command: {sub}\nUsage: hybrid-search [status|query <text>]"

    def _handle_stream(self, cmd: str) -> str:
        """Handle real-time Binance WebSocket stream commands.

        Commands::

            stream start [symbol] [interval]  — Start live kline stream
            stream stop                        — Stop the stream gracefully
            stream status                      — Show stream metrics
            stream intra on/off                — Toggle intra-candle processing

        The stream runs in a background asyncio thread so it does not block
        the chat interface.  Each closed candle is processed through the full
        feature engine → fused memory (SQLite + Qdrant) → decision pipeline.
        Requires: pip install python-binance pandas websockets
        """
        lower = cmd.strip().lower()
        action = lower.replace("stream", "").strip()

        core = getattr(self, "core", None)

        # ── start ──────────────────────────────────────────────────────────
        if action.startswith("start") or action == "on":
            parts = action.replace("start", "").strip().split()
            symbol = parts[0] if parts else "btcusdt"
            interval = parts[1] if len(parts) > 1 else "1m"
            try:
                import asyncio
                import threading
                from modules.realtime_stream import RealtimeStream
                brain = getattr(core, "trading_brain", None) if core else None
                stream = RealtimeStream(symbol=symbol, interval=interval, trading_brain=brain)
                if core:
                    core._realtime_stream = stream

                def _run():
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    try:
                        loop.run_until_complete(stream.start())
                    finally:
                        loop.close()

                t = threading.Thread(target=_run, daemon=True, name="RealtimeStream")
                t.start()
                return (
                    f"🚀 Realtime stream started ✅\n"
                    f"   Symbol: {symbol.upper()}  |  Interval: {interval}\n"
                    f"   Processing: closed candles only (use 'stream intra on' for tick-level)\n"
                    f"   Type 'stream status' to monitor  |  'stream stop' to halt\n"
                    f"   Requires: pip install python-binance pandas websockets"
                )
            except ImportError:
                return (
                    "⚠️  python-binance is not installed.\n"
                    "    Run: pip install python-binance pandas websockets\n"
                    "    Then try 'stream start' again."
                )
            except Exception as exc:
                return f"[Stream start failed: {exc}]"

        # ── stop ───────────────────────────────────────────────────────────
        if action in ("stop", "off"):
            stream = getattr(core, "_realtime_stream", None) if core else None
            if stream is None:
                return "ℹ️  No active realtime stream found."
            stream.stop()
            return "⏹️  Realtime stream stopped ✅"

        # ── status ─────────────────────────────────────────────────────────
        if action in ("status", ""):
            stream = getattr(core, "_realtime_stream", None) if core else None
            if stream is None:
                return (
                    "[Realtime Stream: not started]\n"
                    "  Use 'stream start' to begin live market intelligence."
                )
            st = stream.stats()
            state = "✅ running" if st["running"] else "⏹️ stopped"
            return (
                f"[Realtime Stream Status]\n"
                f"  State:         {state}\n"
                f"  Symbol:        {st['symbol'].upper()}\n"
                f"  Interval:      {st['interval']}\n"
                f"  Intra-candle:  {'✅ on' if st['intra_candle'] else '⏹️ off'}\n"
                f"  Ticks seen:    {st['tick_count']}\n"
                f"  Candles closed:{st['close_count']}\n"
                f"  Buffer size:   {st['buffer_size']}/200\n"
                f"  Last price:    {st['last_price']:.4f}\n"
                f"  Last decision: {st['last_decision']}\n"
                f"  Last candle:   {st['last_ts'] or 'none'}"
            )

        # ── intra toggle ────────────────────────────────────────────────────
        if action.startswith("intra"):
            stream = getattr(core, "_realtime_stream", None) if core else None
            if stream is None:
                return "ℹ️  No active stream — start one first with 'stream start'."
            on = "on" in action
            stream.intra_candle = on
            mode = "tick-level (every tick)" if on else "candle-close only"
            return f"✅ Intra-candle processing {'enabled' if on else 'disabled'} — {mode}"

        return (
            "Usage:\n"
            "  stream start [symbol] [interval]  — Start live stream (default: btcusdt 1m)\n"
            "  stream stop                        — Stop the stream\n"
            "  stream status                      — Show stream metrics\n"
            "  stream intra on                    — Enable tick-level processing\n"
            "  stream intra off                   — Process closed candles only (default)\n"
            "\n"
            "  Requires: pip install python-binance pandas websockets\n"
            "  Env vars: BINANCE_API_KEY, BINANCE_API_SECRET (optional for public streams)"
        )

        """Toggle the NiblitMemory periodic dump loop on or off.

        Commands::

            dump visible    / memory dump visible    / dump on    / memory dump on
            dump invisible  / memory dump invisible  / dump off   / memory dump off

        When *visible*, the dump loop emits a full JSON state snapshot to the
        logger every ``dump_interval`` seconds (useful for debugging).
        When *invisible* (default), the loop runs silently.
        """
        lower = cmd.strip().lower()
        enable = any(kw in lower for kw in ("visible", " on"))
        try:
            from niblit_memory import NiblitMemory
            mem = NiblitMemory()
            return mem.set_dump_verbose(enable)
        except Exception as exc:
            return f"[Memory dump visibility change failed: {exc}]"

    # ─────────────────────────────────
    # LOOP VISIBILITY
    # ─────────────────────────────────
    def _handle_loops(self, cmd: str) -> str:
        lower = cmd.lower().strip()
        # Strip both "loops" and "loop" prefix
        if lower.startswith("loops"):
            action = lower[len("loops"):].strip()
        elif lower.startswith("loop"):
            action = lower[len("loop"):].strip()
        else:
            action = lower
        core = getattr(self, 'core', None)
        if not core:
            return "❌ Core not available"
        if action in ("show", "visible", "on"):
            return safe_call(core._cmd_loops_show) or "✅ Loop output visible"
        elif action in ("hide", "invisible", "off"):
            return safe_call(core._cmd_loops_hide) or "⏹️ Loop output hidden"
        else:
            return safe_call(core._cmd_loops_status) or "Loop status unavailable"

    def _handle_routing(self, cmd: str) -> str:
        lower = cmd.lower().strip()
        action = lower.replace("routing", "").strip()
        core = getattr(self, 'core', None)
        if not core:
            return "❌ Core not available"
        if action in ("show", "on"):
            return safe_call(core._cmd_routing_show) or "✅ Routing detail visible"
        elif action in ("hide", "off"):
            return safe_call(core._cmd_routing_hide) or "⏹️ Routing detail hidden"
        else:
            return safe_call(core._cmd_routing_status) or "Routing status unavailable"

    # ─────────────────────────────────
    # UNIFIED RUNTIME CLI DISPATCH
    # ─────────────────────────────────
    def _handle_unified_runtime_cmd(self, cmd: str) -> str:
        """Forward unified runtime/retrieval commands to UnifiedRuntime.CommandRuntime.

        This ensures CLI and desktop-shell parity for runtime sub-commands.
        """
        try:
            from modules.unified_runtime import get_unified_runtime
            ur = get_unified_runtime()
            state = ur._state  # type: ignore[attr-defined]
            return ur.command_runtime.dispatch(command=cmd, core=self.core, state=state)
        except Exception as exc:
            return f"[unified-runtime] not available: {exc}"
    def _handle_github(self, cmd):
        """Route github sync commands."""
        if not self.core:
            return "[Core not available]"
        lower = cmd.strip().lower()
        if lower in ("github status", "github"):
            if hasattr(self.core, "_cmd_github_status"):
                return safe_call(self.core._cmd_github_status, "")
        if lower.startswith("github pull"):
            if hasattr(self.core, "_cmd_github_pull"):
                return safe_call(self.core._cmd_github_pull, "")
        if lower.startswith("github push"):
            rest = cmd.strip()[len("github push"):].strip()
            if hasattr(self.core, "_cmd_github_push"):
                return safe_call(self.core._cmd_github_push, rest)
        if lower.startswith("github log"):
            rest = cmd.strip()[len("github log"):].strip()
            if hasattr(self.core, "_cmd_github_log"):
                return safe_call(self.core._cmd_github_log, rest)
        return (
            "GitHub Sync commands:\n"
            "  github status         — Git status of Niblit build directory\n"
            "  github pull           — Pull latest changes from GitHub\n"
            "  github push [msg]     — Push self-updates to GitHub\n"
            "  github log [n]        — Show last n commits (default 5)"
        )

    # ─────────────────────────────────
    # BUILD SCANNER
    # ─────────────────────────────────
    def _handle_build(self, cmd):
        """Route build scanner commands."""
        if not self.core:
            return "[Core not available]"
        lower = cmd.strip().lower()
        if lower.startswith("scan build"):
            rest = cmd.strip()[len("scan build"):].strip()
            if hasattr(self.core, "_cmd_scan_build"):
                return safe_call(self.core._cmd_scan_build, rest)
        if lower.startswith("read build file"):
            rest = cmd.strip()[len("read build file"):].strip()
            if hasattr(self.core, "_cmd_read_build_file"):
                return safe_call(self.core._cmd_read_build_file, rest)
        if lower == "build summary":
            if hasattr(self.core, "_cmd_build_summary"):
                return safe_call(self.core._cmd_build_summary, "")
        if lower == "build path":
            if hasattr(self.core, "_cmd_build_path"):
                return safe_call(self.core._cmd_build_path, "")
        # ── Filesystem tree commands ─────────────────────────────────────
        if lower.startswith("tree scan"):
            rest = cmd.strip()[len("tree scan"):].strip()
            if hasattr(self.core, "_cmd_tree_scan"):
                return safe_call(self.core._cmd_tree_scan, rest)
        if lower.startswith("tree read"):
            rest = cmd.strip()[len("tree read"):].strip()
            if hasattr(self.core, "_cmd_tree_read"):
                return safe_call(self.core._cmd_tree_read, rest)
        if lower.startswith("tree write"):
            rest = cmd.strip()[len("tree write"):].strip()
            if hasattr(self.core, "_cmd_tree_write"):
                return safe_call(self.core._cmd_tree_write, rest)
        if lower.startswith("tree edit"):
            rest = cmd.strip()[len("tree edit"):].strip()
            if hasattr(self.core, "_cmd_tree_edit"):
                return safe_call(self.core._cmd_tree_edit, rest)
        # ── Import / deploy improvements ─────────────────────────────────
        if lower.startswith("import improvements") or lower.startswith("deploy improvements") or lower.startswith("hot reload improvements"):
            if hasattr(self.core, "_cmd_import_improvements"):
                return safe_call(self.core._cmd_import_improvements, "")
        return (
            "Build Scanner commands:\n"
            "  scan build [subdir]           — List files in Niblit build directory\n"
            "  read build file <name>        — Read a file from the build directory\n"
            "  build summary                 — Summary of the build directory\n"
            "  build path                    — Show build path and sync status\n"
            "Tree / filesystem commands:\n"
            "  tree scan [path]              — Recursively list a directory tree\n"
            "  tree read <path>              — Read and display a file\n"
            "  tree write <path> <content>   — Write content to a file\n"
            "  tree edit <path> <old>||<new> — Find-and-replace text in a file\n"
            "Improvement deployment:\n"
            "  import improvements           — Hot-reload evolution improvements\n"
            "  deploy improvements           — Alias for import improvements\n"
            "  hot reload improvements       — Alias for import improvements"
        )

    # ─────────────────────────────────
    # CHAT RESPONSE GENERATOR
    # ─────────────────────────────────
    def _get_chat_response(self, query_type):
        """Generate contextual chat response"""
        import random

        responses = {
            'greeting':     self.CHAT_RESPONSES.get('greeting',     ["Hi there!"]),
            'how_are_you':  self.CHAT_RESPONSES.get('how_are_you',  ["I'm doing well!"]),
            'thanks':       self.CHAT_RESPONSES.get('thanks',       ["You're welcome!"]),
            'okay':         self.CHAT_RESPONSES.get('okay',         ["Got it!"]),
            'goodbye':      self.CHAT_RESPONSES.get('goodbye',      ["Goodbye!"]),
            'conversation': self.CHAT_RESPONSES.get('conversation', ["I'd love to chat! What's on your mind?"]),
            'laughter':     self.CHAT_RESPONSES.get('laughter',     ["Ha! 😄"]),
            'compliment':   self.CHAT_RESPONSES.get('compliment',   ["Thank you!"]),
            'apology':      self.CHAT_RESPONSES.get('apology',      ["No worries!"]),
            'confused':     self.CHAT_RESPONSES.get('confused',     ["Let me try again!"]),
            'excited':      self.CHAT_RESPONSES.get('excited',      ["Yes!!"]),
            'sad':          self.CHAT_RESPONSES.get('sad',          ["I'm here for you."]),
            'frustrated':   self.CHAT_RESPONSES.get('frustrated',   ["Let's sort it out."]),
            'bored':        self.CHAT_RESPONSES.get('bored',        ["Let's make this interesting!"]),
            'joke_request': self.CHAT_RESPONSES.get('joke_request', ["Why did the AI fail? It was too honest."]),
            'surprise':     self.CHAT_RESPONSES.get('surprise',     ["Whoa!"]),
            'agree':        self.CHAT_RESPONSES.get('agree',        ["Exactly!"]),
            'disagree':     self.CHAT_RESPONSES.get('disagree',     ["Hmm, I see it differently."]),
        }

        response_list = responses.get(query_type, self.CHAT_RESPONSES.get('greeting', ["How can I help?"]))
        return random.choice(response_list)

    # ─────────────────────────────────
    # LLM-FREE INTELLIGENT RESPONSES
    # ─────────────────────────────────
    def _get_llm_free_response(self, query):
        """Generate intelligent response using internet + self-research"""
        if not self.core:
            return None

        researcher = getattr(self.core, "researcher", None)
        internet = getattr(self.core, "internet", None)

        if not researcher and not internet:
            return None

        try:
            log.debug(f"[LLM-FREE] Researching query: {query}")

            research_results = []

            if researcher and hasattr(researcher, "search"):
                research_results = safe_call(
                    researcher.search,
                    query,
                    max_results=5,
                    use_llm=False,
                    synthesize=False,
                    enable_autonomous_learning=True
                ) or []
            elif internet:
                research_results = safe_call(internet.search, query, max_results=5) or []

            if not research_results:
                return None

            response = self._format_research_response(query, research_results)
            log.debug("[LLM-FREE] Generated researched response")
            return response

        except Exception as e:
            log.error(f"❌ LLM-free response generation failed: {e}")
            return None

    # ─────────────────────────────────
    def _get_knowledge_share_response(self, query: str) -> Optional[str]:
        """Return a curated digest of what Niblit has actually been learning about.

        This is the answer to open-ended "tell me something you've learned" queries.
        It draws directly from the KB's ``topic_knowledge:`` ledger (the comprehension-
        enriched summaries written by KnowledgeComprehension and SelfTeacher) and
        recent ``ale_learned:`` entries.  Never goes to the internet — only shows
        what is genuinely already in the KB.

        Returns a formatted string when ≥1 learned topics are found, or None when
        the KB is still empty (caller should fall through to gap-learning or the LLM).
        """
        if not self.core:
            return None
        kb = (
            getattr(self.core, "knowledge_db", None)
            or getattr(self.core, "memory", None)
        )
        if not kb:
            return None

        try:
            # ── 1. Collect topic_knowledge ledger entries (best source: comprehension-enriched) ─
            ledger_facts: list = []
            if hasattr(kb, "list_facts"):
                all_facts = safe_call(kb.list_facts, 200) or []
                for f in all_facts:
                    if not isinstance(f, dict):
                        continue
                    key = str(f.get("key", ""))
                    val = f.get("value", "")
                    val_str = str(val).strip() if val is not None else ""
                    # topic_knowledge: entries are the single-authoritative digest per topic
                    if key.startswith("topic_knowledge:") and val_str and not val_str.startswith("No data found"):
                        ledger_facts.append(f)

            # ── 2. Fall back to ale_learned: entries when ledger is sparse ────────────────────
            ale_facts: list = []
            if len(ledger_facts) < 3 and hasattr(kb, "list_facts"):
                all_facts = safe_call(kb.list_facts, 100) or []
                for f in all_facts:
                    if not isinstance(f, dict):
                        continue
                    key = str(f.get("key", ""))
                    val = f.get("value", "")
                    if not key.startswith("ale_learned:"):
                        continue
                    # Extract prose from nested dict values
                    if isinstance(val, dict):
                        val_str = (
                            val.get("reflection")
                            or val.get("research")
                            or val.get("summary")
                            or ""
                        )
                    else:
                        val_str = str(val)
                    val_str = val_str.strip()
                    if val_str and not val_str.startswith("No data found") and len(val_str) > 20:
                        ale_facts.append({"key": key, "value": val_str})

            # Combine: ledger first (most readable), then ale backup
            candidates = ledger_facts + ale_facts

            if not candidates:
                return None

            # ── 3. Pick the most recent / diverse entries ─────────────────────────────────────
            # topic_knowledge: entries are keyed "topic_knowledge:<topic>" — deduplicate
            # by topic name so the same topic doesn't appear twice.
            seen_topics: set = set()
            unique: list = []
            for f in candidates:
                key = str(f.get("key", ""))
                # Derive a short topic label for dedup
                if key.startswith("topic_knowledge:"):
                    topic_label = key[len("topic_knowledge:"):]
                elif key.startswith("ale_learned:"):
                    # ale_learned:<topic>:<ts>
                    parts = key[len("ale_learned:"):].rsplit(":", 1)
                    topic_label = parts[0] if parts else key
                else:
                    topic_label = key
                if topic_label and topic_label not in seen_topics:
                    seen_topics.add(topic_label)
                    unique.append(f)
                if len(unique) >= 5:
                    break

            if not unique:
                return None

            # ── 4. Format the digest ──────────────────────────────────────────────────────────
            lines = ["🎓 **Here's what I've been learning about recently:**\n"]
            for fact in unique:
                key = str(fact.get("key", ""))
                val = fact.get("value", "")
                if isinstance(val, dict):
                    val_str = (
                        val.get("reflection")
                        or val.get("research")
                        or val.get("summary")
                        or ""
                    )
                else:
                    val_str = str(val)
                val_str = val_str.strip()
                if not val_str or val_str.startswith("No data found"):
                    continue
                # Build a topic label from the key for the bullet header
                if key.startswith("topic_knowledge:"):
                    topic_label = key[len("topic_knowledge:"):].replace("_", " ").strip()
                elif key.startswith("ale_learned:"):
                    topic_label = key[len("ale_learned:"):].rsplit(":", 1)[0].replace("_", " ").strip()
                else:
                    topic_label = ""
                if topic_label:
                    lines.append(f"📖 **{topic_label}**")
                # Trim to a readable snippet — first 250 chars
                snippet = val_str[:250]
                if len(val_str) > 250:
                    snippet += "..."
                lines.append(f"   {snippet}\n")

            if len(lines) < 2:
                return None

            # Show learning cycle count if available for a sense of "how busy" Niblit has been
            ale = getattr(self.core, "autonomous_engine", None)
            if ale and hasattr(ale, "learning_history"):
                cycles = ale.learning_history.get("research_completed", 0)
                if cycles:
                    lines.append(f"_({cycles} research cycle(s) completed — ask me about any topic above, or try 'recall <topic>' for more detail)_")
            else:
                lines.append("_Ask me about any topic above, or try 'recall <topic>' for more detail._")

            return "\n".join(lines)

        except Exception as exc:
            log.debug("[KNOWLEDGE-SHARE] response failed: %s", exc)
            return None

    def _get_kb_response(self, query: str) -> Optional[str]:
        """Search the knowledge base for facts relevant to *query* and compose
        a direct answer from what Niblit has already learned — no web request.

        Pipeline (in priority order)
        ────────────────────────────
        0. AcademicStudyModule.answer_question() — vocabulary + Tier 1 quads
        1. LanguageModule vocabulary direct lookup
        2. GraphRAGPipeline query (Tier 1 → Tier 2 → Tier 3)
        3. KnowledgeDB recall + LanguageModule post-processing
        4. Raw KB bullets as fallback (only when text is already readable)

        Returns a formatted string when ≥1 relevant facts are found, or None
        when the KB has nothing useful to say on the topic.
        """
        if not self.core:
            return None
        kb = (
            getattr(self.core, "knowledge_db", None)
            or getattr(self.core, "memory", None)
        )
        if not kb:
            return None

        # ── Priority 0: AcademicStudyModule (vocabulary + Tier 1 quads) ─────
        _asm = getattr(self.core, "academic_study", None)
        if _asm:
            try:
                _asm_answer = _asm.answer_question(query)
                if _asm_answer and len(_asm_answer) > 20:
                    return _asm_answer
            except Exception:
                pass

        # ── Priority 1: LanguageModule direct vocab lookup ──────────────────
        _lm = getattr(self.core, "language_module", None)
        if _lm:
            try:
                _lm_topic = _lm.extract_topic(query)
                if _lm_topic:
                    _entry = _lm.lookup(_lm_topic)
                    if _entry:
                        return _lm.format_definition_answer(_lm_topic, _entry["definition"])
            except Exception:
                pass

        # ── Priority 2: GraphRAGPipeline query ──────────────────────────────
        _grp = getattr(getattr(self.core, "graph_rag_bridge", None), "_grp", None)
        if _grp:
            try:
                _rag_result = _grp.query(query, top_k=3)
                _rag_stats = _rag_result.get("retrieval_stats", {})
                if _rag_stats.get("tier1", 0) + _rag_stats.get("tier2", 0) > 0:
                    _hits = _rag_result.get("tier1_hits", []) + _rag_result.get("tier2_hits", [])
                    _sentences = []
                    for h in _hits[:3]:
                        if hasattr(h, "subject"):
                            _sentences.append(
                                f"{h.subject} {str(h.predicate).replace('_', ' ')} {h.object}."
                            )
                        elif isinstance(h, (tuple, list)) and len(h) >= 3:
                            _sentences.append(
                                f"{h[0]} {str(h[1]).replace('_', ' ')} {h[2]}."
                            )
                    if _sentences:
                        topic_word = _lm.extract_topic(query) if _lm else query
                        if _lm:
                            return _lm.format_paragraph(topic_word, _sentences)
                        return " ".join(_sentences)
            except Exception:
                pass

        # Build a short keyword list from the query
        stop = {"what", "is", "are", "how", "the", "a", "an", "do", "does",
                "you", "know", "about", "tell", "me", "explain", "can", "i",
                "to", "of", "in", "for", "on", "and", "or", "with"}
        keywords = [w for w in re.sub(r"[^\w\s]", "", query.lower()).split()
                    if len(w) > 2 and w not in stop]

        if not keywords:
            return None

        try:
            # Try recall-style search first
            facts = []
            for kw in keywords[:3]:
                if hasattr(kb, "recall"):
                    hits = safe_call(kb.recall, kw) or []
                elif hasattr(kb, "search_facts"):
                    hits = safe_call(kb.search_facts, kw) or []
                elif hasattr(kb, "list_facts"):
                    hits = safe_call(kb.list_facts, 20) or []
                else:
                    hits = []
                if isinstance(hits, list):
                    facts.extend(hits)

            # Deduplicate — first by key, then by text content (catches same
            # information stored under different timestamped keys)
            seen_keys: set = set()
            seen_texts: set = set()
            unique_facts = []
            for f in facts:
                if isinstance(f, dict):
                    k = f.get("key", str(f))
                    # Build a normalised snippet of the value for text-dedup
                    raw_val = f.get("value") or f.get("text") or ""
                    if isinstance(raw_val, dict):
                        # Q&A dicts: use the answer text for dedup
                        raw_val = raw_val.get("answer", json.dumps(raw_val))
                    text_key = str(raw_val)[:self._KB_TEXT_DEDUP_LENGTH].lower().strip()
                else:
                    k = str(f)
                    text_key = k[:100].lower().strip()
                if k not in seen_keys and text_key not in seen_texts:
                    seen_keys.add(k)
                    if text_key:
                        seen_texts.add(text_key)
                    unique_facts.append(f)

            if not unique_facts:
                return None

            # Filter out internal system facts that are not user-facing knowledge.
            # The review queue and similar system entries store lists of metadata
            # (e.g. all topics ever taught) under a single key.  recall() matches
            # them whenever *any* topic word appears in their serialised JSON,
            # which would cause unrelated topics to bleed into KB answers.
            _CODE_ARTIFACT_TAGS = frozenset({"evolve", "deploy", "builds", "improvement"})
            # KB key prefixes that store raw code snippets, not prose knowledge
            _CODE_KEY_PREFIXES = (
                "ale_builds:",
                "ale_builds_nlp:",
                "ale_code_research:",
                "ale_github_code:",
                "ale_serpex_code:",
                "ale_internet_code:",
                "ale_so_code:",
                "ale_pypi_code:",
            )
            # Value prefixes that identify source-code file content
            _CODE_VALUE_PREFIXES = (
                "package ",           # Java / Kotlin package declaration
                "import java.",       # bare Java import
                "import kotlin.",
                "#!/usr/bin/env python",  # Python shebang
                "#!/usr/bin/python",
            )

            def _is_knowledge_fact(f):
                if not isinstance(f, dict):
                    return True
                val = f.get("value")
                key = f.get("key", "")
                tags = set(str(t).lower() for t in (f.get("tags") or []))
                # Skip code-artifact facts (evolve/deploy/builds/improvement) —
                # these are generated Python stubs, not human-readable knowledge
                if tags >= {"evolve"} or tags & _CODE_ARTIFACT_TAGS == {"deploy", "improvement"}:
                    return False
                if key.startswith(("ale_evolve_", "ale_evolve_directions:")):
                    return False
                # Skip raw code-snippet namespaces stored by builds indexer and
                # code-research steps — these contain source files / search
                # results, not prose factual knowledge.
                if key.startswith(_CODE_KEY_PREFIXES):
                    return False
                # Skip facts whose value is a list — system queues, not knowledge
                if isinstance(val, list):
                    return False
                # Skip known internal system key namespaces
                if key.startswith("self_teacher:"):
                    return False
                # Skip quiz entries — they contain raw JSON Q&A, not prose
                if key.startswith("quiz:"):
                    return False
                # Skip generated code artifacts — internal KB entries, not human knowledge
                if key.startswith("generated_code:"):
                    return False
                # Skip "No data found" placeholder values — not real knowledge
                val_str = str(val) if val is not None else ""
                if val_str.startswith("No data found"):
                    return False
                # Skip raw reflection metadata entries — their value is only
                # "Themes: x, y, z\n<raw topic>" with no actual knowledge content
                if val_str.startswith("Themes:") and "\n" in val_str and len(val_str) < self._MAX_METADATA_REFLECTION_LENGTH:
                    return False
                # Skip compound reflection headers with no prose content
                if val_str.startswith("[Research reflection") or val_str.startswith("[Code reflection"):
                    return False
                # Skip raw source-code file content — values that begin with a
                # language-level package/import/class declaration are code files,
                # not human-readable factual knowledge.
                if val_str.startswith(_CODE_VALUE_PREFIXES):
                    return False
                return True

            unique_facts = [f for f in unique_facts if _is_knowledge_fact(f)]

            if not unique_facts:
                return None

            # Score by keyword overlap, weighting matches in the key/topic
            # higher than matches buried in the body of a long value.
            # key match (+4) >> value head/summary (+2) >> body (+1)
            # This prevents generic keywords like "data" from matching
            # unrelated entries that merely contain the word in passing.
            _VAL_HEAD_LEN = 150

            def _score(fact):
                key_text = str(fact.get("key", "")).lower()
                val_str = str(fact.get("value", fact)).lower()
                val_head = val_str[:_VAL_HEAD_LEN]
                val_tail = val_str[_VAL_HEAD_LEN:]
                score = 0
                for kw in keywords:
                    if kw in key_text:
                        score += 4
                    elif kw in val_head:
                        score += 2
                    elif kw in val_tail:
                        score += 1
                return score

            # Compute scores once to avoid redundant recalculation during
            # both sort and filter.
            scored_pairs = sorted(
                ((f, _score(f)) for f in unique_facts),
                key=lambda p: p[1],
                reverse=True,
            )
            # Require score >= 2: the keyword must appear in the key or near
            # the start of the value to count as a relevant result.  Incidental
            # mentions buried in a long code snippet or GitHub PR description
            # score only 1 and are excluded.
            top = [f for f, s in scored_pairs if s >= 2][:4]

            if not top:
                return None

            # ── Topic-relevance guard ──────────────────────────────────────────
            # For definition queries (e.g. "what is a human") the keyword list
            # contains only short, common words (e.g. ["human"]).  A fact about
            # AI that merely mentions "human intelligence" in its body scores 2
            # and would be returned — producing a completely wrong answer.
            #
            # Guard: when all keywords are single short words (definition-style
            # query) prefer facts where the extracted topic appears in the KEY.
            # If none of the top facts have the topic in their key, discard
            # the value-body-only matches (score == 2) and only keep key/
            # value-head matches (score >= 4) to avoid false positives.
            _lm_guard = getattr(self.core, "language_module", None)
            if _lm_guard and all(len(kw) <= 12 for kw in keywords):
                try:
                    _q_type = _lm_guard.detect_question_type(query)
                    if _q_type == "definition":
                        _topic = _lm_guard.extract_topic(query)
                        _topic_lc = (_topic or "").lower().strip()
                        # Check if any top fact has the exact topic in its key
                        _has_key_match = any(
                            _topic_lc and _topic_lc in str(f.get("key", "")).lower()
                            for f in top if isinstance(f, dict)
                        )
                        if not _has_key_match:
                            # Require score >= 4 (topic in key) to avoid
                            # returning off-topic facts that merely mention the
                            # keyword word somewhere in their body.
                            top_strict = [f for f, s in scored_pairs if s >= 4][:4]
                            if top_strict:
                                top = top_strict
                            else:
                                # No on-topic fact at all — let gap learning handle it
                                return None
                except Exception:
                    pass

            if not top:
                return None

            # Surface topic_knowledge ledger entries first — they are the single
            # authoritative digest per topic and should appear before raw research
            # fragments or timestamped teach summaries.
            def _is_ledger(f):
                return isinstance(f, dict) and str(f.get("key", "")).startswith("topic_knowledge:")

            top = sorted(top, key=lambda f: (0 if _is_ledger(f) else 1))

            # ── Priority 3: LanguageModule post-processing of raw KB data ──
            # Before emitting raw JSON/metadata bullets, run the top facts
            # through LanguageModule.format_factual_answer() for clean prose.
            _lm_pp = getattr(self.core, "language_module", None)
            if _lm_pp:
                try:
                    _clean_answer = _lm_pp.format_factual_answer(query, top)
                    if _clean_answer:
                        # Also try vocabulary lookup for extra enrichment
                        _topic_pp = _lm_pp.extract_topic(query)
                        _vocab_entry = _lm_pp.lookup(_topic_pp) if _topic_pp else None
                        if _vocab_entry and _topic_pp.lower() not in _clean_answer.lower():
                            _def = _lm_pp.format_definition_answer(_topic_pp, _vocab_entry["definition"])
                            return _def
                        return _clean_answer
                except Exception:
                    pass

            lines = [f"💡 **From my knowledge base on: {query}**\n"]
            for fact in top:
                if isinstance(fact, dict):
                    val = fact.get("value", fact.get("text", ""))
                    # Extract the most human-readable field from nested dicts
                    if isinstance(val, dict):
                        val = (
                            val.get("answer")
                            or val.get("summary")
                            or val.get("research")
                            or val.get("description")
                            or val.get("direction")
                            or val.get("content")
                            or val.get("text")
                            or val.get("code")
                            or json.dumps(val, ensure_ascii=False)
                        )
                    val_str = str(val).strip()
                    # Try to unpack stringified Python dicts (e.g. from code_generator)
                    if val_str.startswith("{") or val_str.startswith("["):
                        try:
                            _parsed = _ast.literal_eval(val_str)
                            if isinstance(_parsed, dict):
                                val_str = str(
                                    _parsed.get("code")
                                    or _parsed.get("answer")
                                    or _parsed.get("summary")
                                    or _parsed.get("description")
                                    or ""
                                ).strip()
                            else:
                                # Lists are system queues, not displayable knowledge
                                val_str = ""
                        except (ValueError, SyntaxError):
                            val_str = ""
                    # Skip placeholder / empty entries at display time too
                    if not val_str or val_str.startswith("No data found"):
                        continue
                    # Skip ISO timestamp-only values — not useful prose
                    if _ISO_TIMESTAMP_RE.match(val_str):
                        continue
                    # Skip known-junk metadata strings
                    if any(junk in val_str for junk in ('"freq":', '"concepts":', '"question":', '"concept":')):
                        continue
                    lines.append(f"• {val_str[:200]}")
                else:
                    val_str = str(fact).strip()
                    if val_str and not val_str.startswith("No data found"):
                        # Skip raw ISO timestamps
                        if _ISO_TIMESTAMP_RE.match(val_str):
                            continue
                        lines.append(f"• {val_str[:200]}")

            # Only return a response when at least one content bullet was added.
            # If every candidate fact was filtered out (empty value, "No data
            # found", reflection metadata, etc.) the list contains only the
            # header line — returning that would show a content-free banner to
            # the user (e.g. "💡 From my knowledge base on: what is wate4"
            # with nothing below).  Returning None lets the caller fall through
            # to gap-learning which gives a much better UX.
            if len(lines) < 2:  # only the header, no bullets
                return None

            lines.append(
                f"\n_Use 'recall {keywords[0]}' to search more, "
                "or 'self-research <topic>' for a live update._"
            )
            return "\n".join(lines)

        except Exception as exc:
            log.debug(f"[KB-RESPONSE] lookup failed: {exc}")
            return None

    # ─────────────────────────────────
    def _get_conversational_response(self, text: str) -> str:
        """Return a direct, self-composed answer for conversational messages
        that are not explicit info-queries.

        Priority order:
        1. Try NiblitPersonality for natural questions & small-talk categories.
        2. Detect casual / open-ended messages and reply naturally — never
           dump knowledge-base results when the user just wants to chat.
        3. If the message contains a real subject, try KB facts.
        4. Status / identity facts synthesised from core.
        5. Trigger gap-learning only as a last resort.
        """
        lower = text.lower().strip()

        # ─── 0. Try NiblitPersonality (natural question + small-talk) ───
        # Avoids importing at module load by going through core if available.
        _personality = None
        if self.core:
            _personality = getattr(self.core, "personality", None)
        if _personality is None:
            try:
                from modules.niblit_personality import NiblitPersonality
                _personality = NiblitPersonality(
                    brain=self.brain,
                )
            except Exception:
                pass

        if _personality is not None:
            # First check for a small-talk category (fast keyword scan)
            st_category = None
            if hasattr(_personality, "classify_small_talk"):
                st_category = _personality.classify_small_talk(text)
            if st_category and isinstance(st_category, str):
                resp = _personality.respond_to_small_talk(st_category)
                if isinstance(resp, str) and resp:
                    return resp

            # Then try the broader natural-question matcher
            nat_resp = _personality.handle_natural_question(text)
            if nat_resp and isinstance(nat_resp, str):
                return nat_resp

        # ─── 1. Casual / open-ended → reply naturally ───────────────────
        _CASUAL_SINGLE = frozenset((
            "talk", "chat", "conversation", "nothing", "nothin",
            "nah", "nope", "just", "bored", "chill",
            "sup", "yo", "hm", "hmm", "idk", "dunno",
        ))
        _CASUAL_MULTI = ("ask me",)
        # Short casual messages (≤ this many words) with a chat marker are
        # treated as conversational openers, not knowledge queries.
        # Use word-level matching to avoid false matches (e.g. "conversational"
        # should not match the casual marker "conversation").
        _MAX_CASUAL_WORDS = 8
        _lower_words = set(lower.split())
        if (
            len(lower.split()) <= _MAX_CASUAL_WORDS
            and (
                bool(_lower_words & _CASUAL_SINGLE)
                or any(m in lower for m in _CASUAL_MULTI)
            )
        ):
            return self._get_chat_response('conversation')

        # ─── 2. Try KB only when the text looks like a real question ────
        # Build keyword list the same way _get_kb_response does; if no
        # meaningful keywords survive the stop-word filter the message is
        # content-free and should *not* trigger a KB dump.
        _stop = {"what", "is", "are", "how", "the", "a", "an", "do", "does",
                 "you", "know", "about", "tell", "me", "explain", "can", "i",
                 "to", "of", "in", "for", "on", "and", "or", "with", "let",
                 "lets", "have", "us", "just", "want", "we", "should", "could",
                 "would", "its", "that", "this", "not", "but", "so", "be",
                 "normal"}
        keywords = [w for w in re.sub(r"[^\w\s]", "", lower).split()
                    if len(w) > 2 and w not in _stop]

        if keywords:
            kb_resp = self._get_kb_response(text)
            if kb_resp:
                return kb_resp

        # ─── 3. Synthesise from what the core knows about itself ────────
        if self.core:
            mem = getattr(self.core, "memory", None)
            fact_count = 0
            if mem and hasattr(mem, "list_facts"):
                try:
                    fact_count = len(safe_call(mem.list_facts, 500) or [])
                except Exception:
                    pass
            ale = getattr(self.core, "autonomous_engine", None)
            ale_cycles = 0
            if ale and hasattr(ale, "learning_history"):
                ale_cycles = ale.learning_history.get("research_cycles", 0)

            # Generic reflection topics the user might ask conversationally
            if any(w in lower for w in ("think", "feel", "opinion", "view", "believe")):
                return (
                    "Based on what I've learned so far, I can reason from my "
                    f"knowledge base ({fact_count} facts, {ale_cycles} research cycles). "
                    "I don't have real feelings, but I can share relevant facts — "
                    "ask me a specific question or try 'recall <topic>'."
                )

        # ─── 4. No meaningful content — offer to chat ───────────────────
        if not keywords:
            return self._get_chat_response('conversation')

        # ─── 5. Real topic but no KB answer — trigger gap learning ──────
        return self._trigger_gap_learning(text, text)

    # ─────────────────────────────────
    # GAP-TRIGGERED SELF-LEARNING
    # ─────────────────────────────────
    def _trigger_gap_learning(self, topic: str, original_query: str) -> str:
        """Called when Niblit has no stored knowledge about *topic*.

        Steps
        ─────
        1. Queue the topic in ALE and KnowledgeDB so background deep-learning
           starts (or continues) as soon as the idle cycle runs.
        2. Attempt a quick live research (researcher → internet) with a short
           window to get *something* useful right now.
        3. If quick research yields results, store them as knowledge facts and
           return a synthesised answer.
        4. If quick research is unavailable / yields nothing, return an honest
           "I am learning about this" message so the user knows to ask again.

        The method never blocks indefinitely — it uses a 20-second timeout on
        the live research step so the caller always gets a prompt reply.
        """
        if not self.core:
            return (
                "I don't have information about that yet. "
                "Try 'learn about <topic>' to queue background research."
            )

        # ── 1. Queue in ALE (background deep learning) ───────────────────────
        # User queries are the strongest learning signal — use priority
        # insertion so ALE studies the topic in the NEXT cycle rather than
        # after all existing topics have cycled through.
        ale = getattr(self.core, "autonomous_engine", None)
        queued_ale = False
        if ale:
            try:
                if hasattr(ale, "prioritize_research_topic"):
                    queued_ale = bool(safe_call(ale.prioritize_research_topic, topic))
                elif hasattr(ale, "add_research_topic"):
                    queued_ale = bool(safe_call(ale.add_research_topic, topic))
            except Exception:
                pass

        # Also queue in KnowledgeDB learning queue
        kb = (
            getattr(self.core, "knowledge_db", None)
            or getattr(self.core, "memory", None)
        )
        queued_kb = False
        if kb and hasattr(kb, "queue_learning"):
            try:
                safe_call(kb.queue_learning, topic)
                queued_kb = True
            except Exception:
                pass

        log.debug(
            "[GAP-LEARNING] Topic '%s' queued — ALE:%s KB:%s",
            topic, queued_ale, queued_kb,
        )

        # ── 2. Quick live research (20-second budget) ─────────────────────────
        researcher = getattr(self.core, "researcher", None)
        internet = getattr(self.core, "internet", None)
        quick_results: list = []

        def _do_quick_research():
            try:
                if researcher and hasattr(researcher, "search"):
                    res = safe_call(
                        researcher.search,
                        original_query,
                        max_results=4,
                        use_llm=False,
                        synthesize=False,
                        enable_autonomous_learning=True,
                    ) or []
                elif internet:
                    res = safe_call(internet.search, original_query, max_results=4) or []
                else:
                    res = []
                quick_results.extend(res if isinstance(res, list) else [])
            except Exception as exc:
                log.debug("[GAP-LEARNING] Quick research failed: %s", exc)

        t = _threading.Thread(target=_do_quick_research, daemon=True)
        t.start()
        t.join(timeout=300)

        # ── 3. Store & respond if we got results ──────────────────────────────
        if quick_results:
            # Persist each result as a KB fact so the next ask hits the cache.
            # Run raw text through KnowledgeDigest so only internalized,
            # metadata-free content is stored (purely additive step).
            # Instantiate digest once per call, outside the per-result loop.
            try:
                from modules.knowledge_digest import KnowledgeDigest as _KD
                _digest = _KD(llm=getattr(self.core, "llm", None))
            except Exception:
                _digest = None  # type: ignore[assignment]

            if kb and hasattr(kb, "add_fact"):
                _store_ts = int(time.time())
                for i, r in enumerate(quick_results[:4]):
                    text_val = (
                        r.get("text", r.get("summary", str(r)))
                        if isinstance(r, dict) else str(r)
                    )
                    if _digest is not None:
                        text_val = _digest.digest(topic, text_val)
                    try:
                        safe_call(
                            kb.add_fact,
                            f"gap_learned:{topic.replace(' ', '_')}:{_store_ts}:{i}",
                            text_val[:_GAP_FACT_MAX_LEN],
                            tags=["gap_learning", "research", "autonomous"],
                        )
                    except Exception:
                        pass

            # Format a direct response
            # Only include snippets that share at least one content keyword
            # with the original query to prevent off-topic results (e.g.
            # "fun shapes" appearing when the user asks "what is having fun").
            _gap_stop = {"what", "is", "are", "how", "the", "a", "an", "do",
                         "does", "you", "tell", "me", "about", "explain"}
            _gap_kws = [
                w for w in re.sub(r"[^\w\s]", "", original_query.lower()).split()
                if len(w) > 2 and w not in _gap_stop
            ]
            parts = [f"🧠 **I just learned about: {original_query}**\n"]
            seen: set = set()
            for r in quick_results[:3]:
                snippet = (
                    r.get("text", r.get("summary", str(r)))
                    if isinstance(r, dict) else str(r)
                )
                snippet = snippet.strip()[:250]
                if not snippet or snippet in seen or len(snippet) <= 10:
                    continue
                # Relevance guard: skip results with no keyword overlap
                if _gap_kws:
                    snippet_lower = snippet.lower()
                    if not any(kw in snippet_lower for kw in _gap_kws):
                        continue
                seen.add(snippet)
                parts.append(f"• {snippet}")
            if len(parts) > 1:
                parts.append(
                    "\n_I've stored this and queued a deeper study in the background._"
                )
                return "\n".join(parts)

        # ── 4. Nothing found immediately — honest message ─────────────────────
        detail = ""
        if queued_ale:
            detail = " I've added it to my autonomous learning queue — ask me again after a few minutes."
        return (
            f"I don't have knowledge about **{original_query}** yet.{detail}\n"
            "While I learn, you can also:\n"
            f"• `self-research {topic}` — run a focused research session now\n"
            f"• `learn about {topic}` — confirm it's in my background learning queue\n"
            "• `toggle-llm on` — enable the AI language model for an immediate answer"
        )

    # ─────────────────────────────────
    def _format_research_response(self, query, results):
        """Format research results into readable response"""
        if not results:
            return f"[No information found for '{query}']"

        formatted = []
        seen = set()

        for result in results:
            if isinstance(result, dict):
                text = result.get("text", result.get("summary", str(result)))
            else:
                text = str(result)

            if text not in seen and len(text) > 10:
                seen.add(text)
                formatted.append(text[:300])

        if not formatted:
            return f"[No relevant information found for '{query}']"

        response = f"📚 **Research Results for: {query}**\n\n"
        for i, result in enumerate(formatted[:3], 1):
            response += f"{i}. {result}...\n\n"

        response += f"\n[Use 'self-research {query}' for more detailed information]"
        return response


    # ─────────────────────────────────
    # MAIN PROCESS
    # ─────────────────────────────────
    def process(self, user_input):
        if not user_input or not isinstance(user_input, str):
            return "Please enter a command or question."
        cleaned = user_input.strip()
        if not cleaned:
            return "Please enter a command or question."
        lower = cleaned.lower()

        self.log_event(f"Incoming: {cleaned}")

        # ── Pause ALE background research while we serve this request ──────────
        # This prevents the autonomous learning engine from competing with the
        # LLM call or SQLite writes during the (typically 1–5 s) response window.
        # Only pause if BOTH pause() and resume() exist — ensuring we can always
        # resume even if an exception occurs before resume is verified.
        _ale = getattr(self.core, "autonomous_engine", None) if self.core else None
        _ale_pause   = getattr(_ale, "pause",  None) if _ale else None
        _ale_resume  = getattr(_ale, "resume", None) if _ale else None
        _ale_active  = callable(_ale_pause) and callable(_ale_resume)
        if _ale_active:
            _ale_pause()

        try:
            result = self._process_inner(cleaned, lower)
        finally:
            if _ale_active:
                _ale_resume()
        # Guard against None/empty responses from any inner path
        if not result or (isinstance(result, str) and not result.strip()):
            return (
                f"I don't have a response for that right now. "
                f"Try 'help' to see available commands, or ask a specific question."
            )
        return result

    def _process_inner(self, cleaned, lower):
        """Internal routing logic — called by process() with ALE already paused."""
        cmd_word = lower.split(" ", 1)[0]

        # Fast-path explicit version command to always return a plain string.
        if lower == "version":
            return "Niblit v1.0.0 — autonomous AI system"

        if cmd_word in self._COMMAND_PREFIX_WORDS or any(lower.startswith(prefix) for prefix in ["show improvements", "run improvement", "improvement-status"]):
            resp = self.handle_command(cleaned)
            self._collect(cleaned, resp, "command")
            return resp

        if cleaned.startswith("/"):
            resp = self.handle_command(cleaned[1:])
            self._collect(cleaned, resp, "slash")
            return resp

        llm_enabled = getattr(self.core, "llm_enabled", True) if self.core else True

        # ══��════════════════════════════════════════════════════════
        # LLM-FREE MODE: Smart routing based on intent
        # ═══════════════════════════════════════════════════════════
        if self.core and not llm_enabled:
            msg_type, subject = self.chat_detector.classify(cleaned)
            log.debug(f"[MESSAGE TYPE] {msg_type} | Subject: {subject}")

            # ─────── SELF-INTROSPECTION (NEW - HIGHEST PRIORITY) ───────
            if msg_type == 'self_introspection':
                log.debug("[INTROSPECTION] Processing self-awareness question")
                response = self._get_self_introspection_response(cleaned)

                if response:
                    self._collect(cleaned, response, "self_introspection")
                    return response

            # ─────── SELF-REFERENTIAL QUERY ───────
            if msg_type == 'self_referential':
                log.debug("[SELF-REF] Answering question about Niblit")
                response = self._get_self_referential_response(cleaned)

                if response:
                    self._collect(cleaned, response, "self_reference")
                    return response

            # ─────── KNOWLEDGE-SHARE QUERY ───────
            # User is asking Niblit to share what it has actually learned.
            # Always route to the KB digest — never to a generic chat reply.
            if msg_type == 'knowledge_share':
                log.debug("[KNOWLEDGE-SHARE] User wants KB digest — querying ledger")
                response = self._get_knowledge_share_response(cleaned)
                if response:
                    self._collect(cleaned, response, "knowledge_share")
                    return response
                # KB empty — fall through to self_referential handler which shows stats
                response = self._get_self_referential_response(cleaned)
                if response:
                    self._collect(cleaned, response, "knowledge_share_stats")
                    return response

            # ─────── CHAT MESSAGE ───────
            if msg_type == 'chat':
                lower_text = cleaned.lower().strip()
                _lt_words = set(lower_text.split())

                if any(p in lower_text for p in ['hi', 'hello', 'hey', 'howdy', 'greetings']):
                    response = self._get_chat_response('greeting')
                elif 'how are you' in lower_text or "how's it" in lower_text or "what's up" in lower_text:
                    response = self._get_chat_response('how_are_you')
                elif 'thank' in lower_text or 'appreciate' in lower_text:
                    response = self._get_chat_response('thanks')
                elif any(p in lower_text for p in ['bye', 'goodbye', 'see you']):
                    response = self._get_chat_response('goodbye')
                elif any(p in lower_text for p in ['ok', 'okay', 'got it', 'nice', 'cool', 'awesome', 'great']):
                    response = self._get_chat_response('okay')
                elif re.search(r'\b(lol|lmao|haha|hehe|😂|😄)\b', lower_text):
                    response = self._get_chat_response('laughter')
                elif re.search(r'\b(sorry|my bad|my fault|oops|apologis|apologiz)\b', lower_text):
                    response = self._get_chat_response('apology')
                elif re.search(r'\b(you(?:\'re| are) (?:great|awesome|amazing|brilliant|smart|cool|the best))\b', lower_text):
                    response = self._get_chat_response('compliment')
                elif re.search(r'\b(tell\s+me\s+)?a?\s*(joke|something funny)\b', lower_text):
                    response = self._get_chat_response('joke_request')
                elif re.search(r'\b(sad|unhappy|down|upset|depressed|feel bad)\b', lower_text):
                    response = self._get_chat_response('sad')
                elif re.search(r'\b(frustrated|annoyed|angry|mad|ugh|argh)\b', lower_text):
                    response = self._get_chat_response('frustrated')
                elif re.search(r'\b(excited|yay|woohoo|yes!)\b', lower_text):
                    response = self._get_chat_response('excited')
                elif re.search(r'\b(bored|boring|nothing to do)\b', lower_text):
                    response = self._get_chat_response('bored')
                elif re.search(r'\b(wow|whoa|no way|seriously|omg)\b', lower_text):
                    response = self._get_chat_response('surprise')
                elif re.search(r'\b(confused|don\'t understand|not sure what you mean)\b', lower_text):
                    response = self._get_chat_response('confused')
                elif (
                    any(kw in _lt_words for kw in ['talk', 'chat', 'conversation', 'nothing', 'nothin', 'nah', 'nope', 'just'])
                    or 'ask me' in lower_text
                ):
                    response = self._get_chat_response('conversation')
                else:
                    response = self._get_chat_response('greeting')

                self._collect(cleaned, response, "chat")
                return response

            # ─────── SYSTEM QUERY ───────
            if msg_type == 'system':
                lower_text = cleaned.lower().strip()
                if 'time' in lower_text:
                    response = f"Current time: {timestamp()}"
                elif 'status' in lower_text or 'health' in lower_text:
                    response = self.handle_command('status')
                elif 'memory' in lower_text:
                    response = "Using local memory database with autonomous learning"
                else:
                    response = self.handle_command(cleaned)

                self._collect(cleaned, response, "system")
                return response

            # ─────── INFORMATION QUERY ───────
            if msg_type == 'info_query':
                log.debug(f"[QUERY] Information query detected: {subject}")
                # 1. Try knowledge base first — no network required
                kb_resp = self._get_kb_response(cleaned)
                if kb_resp and kb_resp.strip():
                    self._collect(cleaned, kb_resp, "kb_response")
                    return kb_resp
                # 2. No KB answer — trigger gap learning (quick research + ALE queue)
                gap_topic = subject or cleaned
                response = self._trigger_gap_learning(gap_topic, cleaned)
                self._collect(cleaned, response, "gap_learning")
                return response

            # ─────── GENERAL FALLBACK ───────
            # For conversational / unclassified messages, compose an answer
            # from stored knowledge; if nothing found, trigger gap learning.
            response = self._get_conversational_response(cleaned)
            if response and response.strip():
                self._collect(cleaned, response, "conversational")
                return response

            # Final safety net — this path should be rare since
            # _get_conversational_response always returns a string
            resp = "[I don't have specific information. Try: 'self-research <topic>' to learn more, or 'toggle-llm on' to use AI responses]"
            self._collect(cleaned, resp, "blocked")
            return resp

        # ═══════════════════════════════════════════════════════════
        # NORMAL MODE: Use brain with LLM or fallback to core
        # ═══════════════════════════════════════════════════════════
        # Pre-intercept: knowledge-share and self-referential queries about what
        # Niblit has learned should ALWAYS return KB content directly.  Passing
        # them to the LLM produces generic "How can I help?" responses because
        # the LLM has no KB context.  Check intent first; only fall through to
        # brain.think() when the KB has nothing to show.
        #
        # GUARD: COMMAND_PREFIXES (e.g. "notifications", "status", "loops") are
        # dispatched to handle_command() at the top of process() and never reach
        # this block.  The explicit check below is a defensive belt-and-suspenders
        # guard so that adding new KNOWLEDGE_SHARE_PATTERNS in the future cannot
        # accidentally swallow a command word.
        _pre_type, _ = self.chat_detector.classify(cleaned)
        if _pre_type in ('knowledge_share', 'self_referential') and cmd_word not in self.COMMAND_PREFIXES:
            log.debug("[PRE-INTERCEPT] %s query — trying KB before LLM", _pre_type)
            _pre_resp = self._get_knowledge_share_response(cleaned)
            if not _pre_resp and _pre_type == 'self_referential':
                # self_referential with no KB content → stats/identity page
                _pre_resp = self._get_self_referential_response(cleaned)
            if _pre_resp:
                self._collect(cleaned, _pre_resp, "knowledge_share_normal")
                return _pre_resp
            # KB empty — let the LLM try (it may still give a useful answer)

        if hasattr(self.brain, "think"):
            response = safe_call(self.brain.think, cleaned)
        else:
            response = safe_call(self.brain.handle, cleaned)

        # Try core.handle as fallback
        if not response or response == cleaned:
            if self.core and hasattr(self.core, "handle"):
                response = safe_call(self.core.handle, cleaned)

        # When the brain/LLM returned an error string (all inference backends
        # unavailable), degrade gracefully to static chat responses so that
        # simple greetings like "hi" never show raw error text to the user.
        _llm_error_prefixes = (
            "[HFBrain offline", "[LocalBrain", "[BrainRouter",
            "[NiblitCloud", "[ChatCompletion",
        )
        if isinstance(response, str) and any(response.startswith(p) for p in _llm_error_prefixes):
            _fb_type, _ = self.chat_detector.classify(cleaned)
            if _fb_type == 'chat':
                lower_text = cleaned.lower().strip()
                if any(p in lower_text for p in ['hi', 'hello', 'hey', 'howdy', 'greetings']):
                    response = self._get_chat_response('greeting')
                elif 'how are you' in lower_text or "how's it" in lower_text or "what's up" in lower_text:
                    response = self._get_chat_response('how_are_you')
                elif 'thank' in lower_text or 'appreciate' in lower_text:
                    response = self._get_chat_response('thanks')
                elif any(p in lower_text for p in ['bye', 'goodbye', 'see you']):
                    response = self._get_chat_response('goodbye')
                elif re.search(r'\b(lol|lmao|haha|hehe|😂|😄)\b', lower_text):
                    response = self._get_chat_response('laughter')
                elif re.search(r'\b(sorry|my bad|oops|apologis|apologiz)\b', lower_text):
                    response = self._get_chat_response('apology')
                else:
                    response = self._get_chat_response('conversation')

        log.debug(f"[ROUTER RESPONSE] {str(response)[:100]}")
        self._collect(cleaned, response, "brain")
        return response

    # ──────────────────────────────────
    # COMMAND HANDLER
    # ──────────────────────────────────
    def handle_command(self, cmd):
        ts = timestamp()
        lower = cmd.lower().strip()

        # ===== LIVE UPDATER COMMANDS =====
        if lower.startswith("reload "):
            module_name = cmd[len("reload "):].strip()
            if not module_name:
                return "Usage: reload <module.name>  e.g. reload modules.knowledge_db"
            if self.core and getattr(self.core, "live_updater", None):
                result = self.core.live_updater.reload_module(module_name)
                return result["message"]
            # Fallback: try importlib.reload directly
            try:
                import importlib, sys
                mod = sys.modules.get(module_name)
                if mod is None:
                    mod = importlib.import_module(module_name)
                importlib.reload(mod)
                return f"✅ Module '{module_name}' reloaded (direct fallback)."
            except Exception as e:
                return f"❌ Reload failed for '{module_name}': {e}"

        if lower in ("upgrade", "update-self", "update self"):
            if self.core and getattr(self.core, "live_updater", None):
                changed = self.core.live_updater.reload_all_changed()
                if not changed:
                    return "✅ All modules are up-to-date — no changes detected on disk."
                msgs = [r["message"] for r in changed]
                return "🔄 **Self-Upgrade Complete:**\n" + "\n".join(f"  • {m}" for m in msgs)
            return "[LiveUpdater not available — restart to pick up file changes]"

        if lower in ("update-history", "reload-history"):
            if self.core and getattr(self.core, "live_updater", None):
                return self.core.live_updater.summarize_history()
            return "[LiveUpdater not available]"

        # ===== STRUCTURAL AWARENESS COMMANDS =====
        if lower in ("my structure", "show structure", "niblit structure", "struct", "sa-structure"):
            sa = self.core and getattr(self.core, "structural_awareness", None)
            if sa:
                return sa.component_report(self.core)
            return "[StructuralAwareness not available]"

        if lower in ("my threads", "active threads", "threads", "sa-threads"):
            sa = self.core and getattr(self.core, "structural_awareness", None)
            if sa:
                return sa.thread_report()
            import threading
            lines = [f"🧵 Active threads ({threading.active_count()}):"]
            for t in threading.enumerate():
                lines.append(f"  • {t.name} ({'alive' if t.is_alive() else 'dead'})")
            return "\n".join(lines)

        if lower in ("my loops", "active loops", "loops", "background loops", "sa-loops"):
            sa = self.core and getattr(self.core, "structural_awareness", None)
            if sa:
                return sa.loop_report(self.core)
            return "[StructuralAwareness not available]"

        if lower in ("my modules", "loaded modules", "modules", "sa-modules"):
            sa = self.core and getattr(self.core, "structural_awareness", None)
            if sa:
                return sa.module_report()
            return "[StructuralAwareness not available]"

        if lower in ("my commands", "all commands", "sa-commands"):
            registry = getattr(self.core, "command_registry", None) if self.core else None
            if registry is not None:
                context = {"surface": "discoverability"}
                if hasattr(self.core, "_command_registry_snapshot"):
                    context.update(self.core._command_registry_snapshot())  # pylint: disable=protected-access
                return registry.detailed_report(context=context, surface="discoverability")
            sa = self.core and getattr(self.core, "structural_awareness", None)
            if sa:
                return sa.command_report(router=self)
            return self.help_text()

        if lower in ("runtime status", "live status", "dashboard", "sa-dashboard"):
            sa = self.core and getattr(self.core, "structural_awareness", None)
            if sa:
                return sa.runtime_dashboard(core=self.core, router=self)
            return self.handle_command("status")

        # Unified runtime provider switch: 'runtime provider <name>'
        if lower.startswith("runtime provider "):
            return self._handle_unified_runtime_cmd(cmd)

        # Unified runtime inference: 'runtime infer <prompt>'
        if lower.startswith("runtime infer "):
            return self._handle_unified_runtime_cmd(cmd)
        if (
            lower.startswith("retrieval ")
            or lower.startswith("memory-retrieval ")
            or lower.startswith("adaptive-retrieval ")
            or lower.startswith("cognition-retrieval ")
            or lower in {"retrieval", "memory-retrieval", "adaptive-retrieval", "cognition-retrieval"}
        ):
            return self._handle_unified_runtime_cmd(cmd)

        if lower in ("how do i work", "operational flow", "my flow", "loop flow", "sa-flow"):
            sa = self.core and getattr(self.core, "structural_awareness", None)
            if sa:
                return sa.operational_flow()
            return self._get_self_referential_response("how do you work")

        if lower in ("resource usage", "my resources", "memory usage", "sa-resources"):
            sa = self.core and getattr(self.core, "structural_awareness", None)
            if sa:
                return sa.resource_report()
            return "[StructuralAwareness not available]"

        if lower in ("sa-awareness", "my awareness", "structural awareness"):
            sa = self.core and getattr(self.core, "structural_awareness", None)
            if sa:
                sections = [
                    sa.component_report(self.core),
                    "",
                    sa.loop_report(self.core),
                    "",
                    sa.command_report(router=self),
                    "",
                    sa.resource_report(),
                ]
                return "\n".join(sections)
            return "[StructuralAwareness not available]"

        # ===== CODE GENERATION & COMPILER COMMANDS =====
        if lower.startswith("generate code ") or lower.startswith("generate-code "):
            if self.core and hasattr(self.core, "_cmd_generate_code"):
                rest = cmd[cmd.index(" ", cmd.index(" ") + 1):].strip()
                return safe_call(self.core._cmd_generate_code, rest) or "[Code gen failed]"
            return "[CodeGenerator not available]"

        if lower.startswith("run code ") or lower.startswith("run-code "):
            if self.core and hasattr(self.core, "_cmd_run_code"):
                rest = cmd[cmd.index(" ", cmd.index(" ") + 1):].strip()
                return safe_call(self.core._cmd_run_code, rest) or "[Code run failed]"
            return "[CodeCompiler not available]"

        if lower.startswith("fix code ") or lower.startswith("fix-code "):
            if self.core and hasattr(self.core, "_cmd_fix_code"):
                prefix = "fix code " if lower.startswith("fix code ") else "fix-code "
                rest = cmd[len(prefix):].strip()
                return safe_call(self.core._cmd_fix_code, rest) or "[Code fix failed]"
            return "[CodeErrorFixer not available]"

        if lower.startswith("validate "):
            if self.core and hasattr(self.core, "_cmd_validate_code"):
                rest = cmd[len("validate "):].strip()
                return safe_call(self.core._cmd_validate_code, rest) or "[Validate failed]"
            return "[CodeCompiler not available]"

        if lower.startswith("execute file ") or lower.startswith("exec file "):
            if self.core and hasattr(self.core, "_cmd_execute_file"):
                filepath = cmd.split(None, 2)[-1].strip()
                return safe_call(self.core._cmd_execute_file, filepath) or "[Execute failed]"
            return "[FilesystemManager not available]"

        if lower.startswith("read file "):
            if self.core and hasattr(self.core, "_cmd_read_file"):
                filepath = cmd[len("read file "):].strip()
                return safe_call(self.core._cmd_read_file, filepath) or "[Read failed]"
            return "[FilesystemManager not available]"

        if lower.startswith("write file "):
            if self.core and hasattr(self.core, "_cmd_write_file"):
                rest = cmd[len("write file "):].strip()
                return safe_call(self.core._cmd_write_file, rest) or "[Write failed]"
            return "[FilesystemManager not available]"

        if lower.startswith("list files") or lower in ("ls", "list dir", "list directory"):
            if self.core and hasattr(self.core, "_cmd_list_files"):
                parts = cmd.split(None, 2)
                dirpath = parts[-1].strip() if len(parts) > 2 else "."
                return safe_call(self.core._cmd_list_files, dirpath) or "[List failed]"
            return "[FilesystemManager not available]"

        if lower in ("file environment", "filesystem info", "fs info"):
            if self.core and hasattr(self.core, "_cmd_file_environment"):
                return safe_call(self.core._cmd_file_environment) or "[File env failed]"
            return "[FilesystemManager not available]"

        if lower.startswith("study language ") or lower.startswith("learn language "):
            if self.core and hasattr(self.core, "_cmd_study_language"):
                lang = cmd.split(None, 2)[-1].strip()
                return safe_call(self.core._cmd_study_language, lang) or "[Study failed]"
            return "[CodeGenerator not available]"

        if lower.startswith("code templates") or lower == "list templates":
            if self.core and hasattr(self.core, "_cmd_list_templates"):
                lang = cmd.split(None, 2)[-1].strip() if len(cmd.split()) > 2 else ""
                return safe_call(self.core._cmd_list_templates, lang) or "[Templates failed]"
            return "[CodeGenerator not available]"

        if lower in ("available languages", "compiler languages", "supported languages"):
            if self.core and hasattr(self.core, "_cmd_available_languages"):
                return safe_call(self.core._cmd_available_languages) or "[Languages failed]"
            return "[Code modules not available]"

        # ===== SOFTWARE STUDIER COMMANDS =====
        if lower.startswith("study software ") or lower.startswith("learn software "):
            if self.core and hasattr(self.core, "_cmd_study_software"):
                cat = cmd.split(None, 2)[-1].strip()
                return safe_call(self.core._cmd_study_software, cat) or "[Study failed]"
            return "[SoftwareStudier not available]"

        if lower.startswith("software categories") or lower == "list software":
            if self.core and hasattr(self.core, "_cmd_software_categories"):
                return safe_call(self.core._cmd_software_categories) or "[Categories failed]"
            return "[SoftwareStudier not available]"

        if lower.startswith("analyze architecture ") or lower.startswith("study architecture "):
            if self.core and hasattr(self.core, "_cmd_analyze_architecture"):
                arch = cmd.split(None, 2)[-1].strip()
                return safe_call(self.core._cmd_analyze_architecture, arch) or "[Analysis failed]"
            return "[SoftwareStudier not available]"

        if lower.startswith("design software ") or lower.startswith("design-software "):
            if self.core and hasattr(self.core, "_cmd_design_software"):
                desc = cmd.split(None, 2)[-1].strip()
                return safe_call(self.core._cmd_design_software, desc) or "[Design failed]"
            return "[SoftwareStudier not available]"

        if lower in ("what have i studied", "studied software", "software studied"):
            if self.core and hasattr(self.core, "_cmd_software_studied"):
                return safe_call(self.core._cmd_software_studied) or "[Studied failed]"
            return "[SoftwareStudier not available]"

        # ===== EVOLVE ENGINE COMMANDS =====
        if lower in ("evolve", "evolve step", "run evolve"):
            if self.core and hasattr(self.core, "_cmd_evolve_step"):
                return safe_call(self.core._cmd_evolve_step) or "[Evolve failed]"
            return "[EvolveEngine not available]"

        if lower in ("evolve start", "start evolving", "start evolution"):
            if self.core and hasattr(self.core, "_cmd_evolve_start"):
                return safe_call(self.core._cmd_evolve_start) or "[Evolve start failed]"
            return "[EvolveEngine not available]"

        if lower in ("evolve stop", "stop evolving", "stop evolution"):
            if self.core and hasattr(self.core, "_cmd_evolve_stop"):
                return safe_call(self.core._cmd_evolve_stop) or "[Evolve stop failed]"
            return "[EvolveEngine not available]"

        if lower in ("evolve status", "evolution status"):
            if self.core and hasattr(self.core, "_cmd_evolve_status"):
                return safe_call(self.core._cmd_evolve_status) or "[Evolve status failed]"
            return "[EvolveEngine not available]"

        if lower in ("evolve history", "evolution history"):
            if self.core and hasattr(self.core, "_cmd_evolve_history"):
                return safe_call(self.core._cmd_evolve_history) or "[Evolve history failed]"
            return "[EvolveEngine not available]"

        # ===== CODE RESEARCH COMMANDS =====
        if lower.startswith("research code ") or lower.startswith("research-code "):
            if self.core and hasattr(self.core, "_cmd_research_code"):
                rest = cmd.split(None, 2)[-1].strip()
                return safe_call(self.core._cmd_research_code, rest) or "[Research code failed]"
            return "[Code research not available]"
        if lower == "show improvements":
            if self.core and hasattr(self.core, "_cmd_show_improvements"):
                return safe_call(self.core._cmd_show_improvements, cmd)
            return "[Improvements command handler not available]"

        if lower == "run improvement-cycle":
            if self.core and hasattr(self.core, "_cmd_run_improvement_cycle"):
                return safe_call(self.core._cmd_run_improvement_cycle, cmd)
            return "[Improvements command handler not available]"

        if lower == "improvement-status":
            if self.core and hasattr(self.core, "_cmd_improvement_status"):
                return safe_call(self.core._cmd_improvement_status, cmd)
            return "[Improvements command handler not available]"

        # ===== INTELLIGENT REASONING COMMANDS =====
        if lower in ("reasoning build", "reasoning-build", "build knowledge graph"):
            if self.core and hasattr(self.core, "_cmd_reasoning_build"):
                return safe_call(self.core._cmd_reasoning_build)
            return "[ReasoningEngine not available]"

        if lower.startswith("reasoning chain ") or lower.startswith("reasoning-chain "):
            concept = cmd.split(None, 2)[-1].strip()
            if self.core and hasattr(self.core, "_cmd_reasoning_chain"):
                return safe_call(self.core._cmd_reasoning_chain, concept)
            return "[ReasoningEngine not available]"

        if lower in ("reasoning infer", "reasoning-infer", "infer knowledge"):
            if self.core and hasattr(self.core, "_cmd_reasoning_infer"):
                return safe_call(self.core._cmd_reasoning_infer)
            return "[ReasoningEngine not available]"

        if lower in ("reasoning", "reasoning status", "reasoning-status"):
            if self.core and hasattr(self.core, "_cmd_reasoning_status"):
                return safe_call(self.core._cmd_reasoning_status)
            return "[ReasoningEngine not available]"

        if lower.startswith("reasoning cot ") or lower.startswith("reasoning-cot "):
            question = cmd.split(None, 2)[-1].strip()
            if self.core and hasattr(self.core, "_cmd_reasoning_cot"):
                return safe_call(self.core._cmd_reasoning_cot, question)
            return "[ReasoningEngine not available]"

        if lower.startswith("reasoning paths ") or lower.startswith("reasoning-paths "):
            concept = cmd.split(None, 2)[-1].strip()
            if self.core and hasattr(self.core, "_cmd_reasoning_paths"):
                return safe_call(self.core._cmd_reasoning_paths, concept)
            return "[ReasoningEngine not available]"

        if lower in ("reasoning contradict", "reasoning-contradict", "detect contradictions"):
            if self.core and hasattr(self.core, "_cmd_reasoning_contradict"):
                return safe_call(self.core._cmd_reasoning_contradict)
            return "[ReasoningEngine not available]"

        # ===== AGENTIC WORKFLOW COMMANDS =====
        if lower.startswith("agentic run ") or lower.startswith("agentic-run "):
            spec = cmd.split(None, 2)[-1].strip()
            if self.core and hasattr(self.core, "_cmd_agentic_run"):
                return safe_call(self.core._cmd_agentic_run, spec)
            return "[AgenticWorkflow not available]"

        if lower in ("agentic list", "agentic-list", "list workflows", "agentic workflows"):
            if self.core and hasattr(self.core, "_cmd_agentic_list"):
                return safe_call(self.core._cmd_agentic_list)
            return "[AgenticWorkflow not available]"

        if lower in ("agentic", "agentic status", "agentic-status"):
            if self.core and hasattr(self.core, "_cmd_agentic_status"):
                return safe_call(self.core._cmd_agentic_status)
            return "[AgenticWorkflow not available]"

        # ===== ENTERPRISE UTILITY COMMANDS =====
        if lower in ("enterprise", "enterprise summary", "enterprise-summary"):
            if self.core and hasattr(self.core, "_cmd_enterprise_summary"):
                return safe_call(self.core._cmd_enterprise_summary)
            return "[EnterpriseUtility not available]"

        if lower.startswith("enterprise audit") or lower.startswith("enterprise-audit"):
            spec = lower.split(None, 2)[-1] if len(lower.split()) > 2 else ""
            if self.core and hasattr(self.core, "_cmd_enterprise_audit"):
                return safe_call(self.core._cmd_enterprise_audit, spec)
            return "[EnterpriseUtility not available]"

        if lower in ("enterprise health", "enterprise-health"):
            if self.core and hasattr(self.core, "_cmd_enterprise_health"):
                return safe_call(self.core._cmd_enterprise_health)
            return "[EnterpriseUtility not available]"

        if lower in ("enterprise sla", "enterprise-sla"):
            if self.core and hasattr(self.core, "_cmd_enterprise_sla"):
                return safe_call(self.core._cmd_enterprise_sla)
            return "[EnterpriseUtility not available]"

        # ===== MULTIMODAL INTELLIGENCE COMMANDS =====
        if lower.startswith("multimodal process ") or lower.startswith("multimodal-process "):
            spec = cmd.split(None, 2)[-1].strip()
            if self.core and hasattr(self.core, "_cmd_multimodal_process"):
                return safe_call(self.core._cmd_multimodal_process, spec)
            return "[MultimodalIntelligence not available]"

        if lower in ("multimodal", "multimodal status", "multimodal-status"):
            if self.core and hasattr(self.core, "_cmd_multimodal_status"):
                return safe_call(self.core._cmd_multimodal_status)
            return "[MultimodalIntelligence not available]"

        # ===== COLLABORATIVE SYSTEMS COMMANDS =====
        if lower in ("collab", "collab status", "collab-status", "collaboration status"):
            if self.core and hasattr(self.core, "_cmd_collab_status"):
                return safe_call(self.core._cmd_collab_status)
            return "[CollaborativeLearner not available]"

        if lower.startswith("collab register ") or lower.startswith("collab-register "):
            spec = cmd.split(None, 2)[-1].strip()
            if self.core and hasattr(self.core, "_cmd_collab_register"):
                return safe_call(self.core._cmd_collab_register, spec)
            return "[CollaborativeLearner not available]"

        if lower.startswith("collab request ") or lower.startswith("collab-request "):
            spec = cmd.split(None, 2)[-1].strip()
            if self.core and hasattr(self.core, "_cmd_collab_request"):
                return safe_call(self.core._cmd_collab_request, spec)
            return "[CollaborativeLearner not available]"

        # AUTONOMOUS LEARNING COMMANDS
        if lower.startswith("loops ") or lower == "loops" or lower.startswith("loop ") or lower == "loop":
            return self._handle_loops(cmd)

        if lower.startswith("routing ") or lower == "routing":
            return self._handle_routing(cmd)

        if lower.startswith("study my code") or lower.startswith("describe my architecture") or lower.startswith("read my code"):
            if self.core and hasattr(self.core, 'personality') and self.core.personality:
                parts = cmd.split(None, 3)
                module = parts[-1] if len(parts) > 3 else ""
                return self.core.personality.describe_architecture(module)
            return "❌ Personality module not available"

        if lower == "notifications":
            core = getattr(self, 'core', None)
            if core and hasattr(core, '_cmd_notifications'):
                return safe_call(core._cmd_notifications)
            return "No pending notifications"

        # AUTONOMOUS LEARNING COMMANDS (original)
        if lower.startswith("autonomous-learn"):
            return self._handle_autonomous_learn(cmd)

        # AUTO-RESEARCH CONTROL COMMANDS (start/stop/status/pause/resume)
        if lower.startswith("auto-research"):
            return self._handle_auto_research(cmd)

        # FILTERED SWING TRADER V3 (check BEFORE generic 'trading' so
        # 'trading swing ...' is routed here rather than to TradingBrain)
        if lower.startswith("trading swing"):
            return self._handle_trading_swing(cmd)

        # TRADING STUDY — study/reflect/metacognition for lean+live trading (additive)
        # Check BEFORE generic 'trading' so 'trading study ...' routes here.
        if lower.startswith("trading study"):
            return self._handle_trading_study(cmd)

        # TRADING BRAIN COMMANDS (start/stop/status/cycle)
        if lower == 'freqtrade' or lower.startswith('freqtrade '):
            from modules.freqtrade_operator import handle_freqtrade_command
            return handle_freqtrade_command(cmd)

        if lower.startswith("trading"):
            return self._handle_trading(cmd)

        # REALTIME STREAM COMMANDS
        if lower.startswith("stream"):
            return self._handle_stream(cmd)

        # BUILDS INTEGRATION COMMANDS
        if lower.startswith("builds"):
            return self._handle_builds_integration(cmd)

        # DYNAMIC TOPIC ENRICHMENT COMMANDS
        if lower.startswith("refresh-topics") or lower.startswith("refresh topics"):
            return self._handle_refresh_topics(cmd)

        # PARAMETER MANAGER — on-demand reload (additive)
        if lower in ("reload_params", "reload-params"):
            return self._handle_reload_params()

        # EXPLICIT SELF-HEAL TRIGGER (additive)
        if lower in ("run_selfheal", "run-selfheal"):
            return self._handle_run_selfheal()

        # LEAN CLI / QuantConnect — backtesting, live trading, REST API (additive)
        if lower == "lean" or lower.startswith("lean "):
            return self._handle_lean(cmd)

        # MULTI-PROVIDER MARKET DATA (additive)
        if lower in ("market", "market data") or lower.startswith("market "):
            return self._handle_market_data(cmd)

        # HARDWARE SCANNER (additive)
        if lower in ("hardware", "hardware scan") or lower.startswith("hardware "):
            return self._handle_hardware(cmd)

        # OS INTEGRATION / PLATFORM BOOTSTRAP (additive)
        if lower in ("os", "platform") or lower.startswith("os ") or lower.startswith("platform "):
            return self._handle_os(cmd)

        # BIOS / UEFI INTEGRATION (additive)
        if lower in ("bios",) or lower.startswith("bios "):
            return self._handle_bios(cmd)

        # KERNEL INTEGRATION (sysctl/modules/dmesg) — krnl prefix only (additive)
        if lower == "krnl" or lower.startswith("krnl "):
            return self._handle_krnl(cmd)

        # DEVICE CONTROL / SANDBOXED CMD EXECUTION (additive)
        if lower in ("ctrl",) or lower.startswith("cmd exec") or lower.startswith("ctrl "):
            return self._handle_device_ctrl(cmd)

        # DEVICE MESH — LAN discovery + spread (additive)
        if lower in ("mesh",) or lower.startswith("mesh "):
            return self._handle_mesh(cmd)

        # GITHUB DEEP RESEARCH — trending + tracked repos (additive)
        if lower in ("github-deep", "github deep") or \
                lower.startswith("github-deep ") or lower.startswith("github deep "):
            return self._handle_github_deep(cmd)

        # SECURITY MEMBRANE — rate-limit, anomaly detection, intrusion log (additive)
        if lower in ("security", "sec-membrane") or \
                lower.startswith("security ") or lower.startswith("sec-membrane "):
            return self._handle_security(cmd)

        # ADVANCED CYBER MEMBRANE — injection guard, output scrub, tracker, firewall (additive)
        if (lower in ("cyber", "cyber-membrane", "cybermembrane", "membrane") or
                lower.startswith("cyber ") or lower.startswith("cyber-membrane ") or
                lower.startswith("cybermembrane ") or lower.startswith("membrane ")):
            return self._handle_cyber_membrane(cmd)

        # DEFENSIVE EVOLUTION LOOP — self-attacking immunity loop (additive)
        if (lower in ("evolution", "evo") or
                lower.startswith("evolution ") or lower.startswith("evo ")):
            return self._handle_evolution(cmd)

        # COGNITIVE GRAPH KERNEL v1.0 — unified event-driven runtime (additive)
        if (lower in ("cgk", "cognitive-graph", "cognitivegraph") or
                lower.startswith("cgk ") or lower.startswith("cognitive-graph ") or
                lower.startswith("cognitivegraph ")):
            return self._handle_cognitive_graph_kernel(cmd)

        # FORTRESS CYCLE — unified FortressCycle via CognitiveGraphKernel (additive)
        if (lower in ("fortress",) or lower.startswith("fortress ")):
            return self._handle_fortress(cmd)

        # UNIVERSE REGISTRY — manage universes (additive)
        if lower in ("universe", "universes") or lower.startswith("universe "):
            return self._handle_universe(cmd)

        # EVOLUTION QUEUE — manage evolution proposals (additive)
        if lower in ("evolution-queue", "evo-queue", "evq") or \
                lower.startswith("evolution-queue ") or lower.startswith("evo-queue ") or \
                lower.startswith("evq "):
            return self._handle_evolution_queue(cmd)

        # CROSS-ENVIRONMENT STATE MANAGER (additive)
        if lower in ("env-state", "envstate") or \
                lower.startswith("env-state ") or lower.startswith("envstate "):
            return self._handle_env_state(cmd)

        # ENVIRONMENT ADAPTER REGISTRY (additive)
        if lower in ("env-adapter", "envadapter") or \
                lower.startswith("env-adapter ") or lower.startswith("envadapter "):
            return self._handle_env_adapter(cmd)

        # NIBLIT SELF-IMPROVING RUNTIME ENVIRONMENT (additive)
        if lower in ("niblit-runtime", "nrt") or \
                lower.startswith("niblit-runtime ") or lower.startswith("nrt "):
            return self._handle_niblit_runtime(cmd)

        # GAME ENGINE COMMANDS (additive)
        if lower == "game" or lower.startswith("game "):
            return self._handle_game(cmd)

        # UNIVERSAL FILE MANAGER COMMANDS (additive)
        if lower == "file" or lower.startswith("file "):
            return self._handle_file(cmd)

        # DEPLOYMENT BRIDGE (additive)
        if lower in ("deploy-bridge", "deployment-bridge") or lower.startswith("deploy-bridge ") or lower.startswith("deployment-bridge "):
            return self._handle_deploy_bridge(cmd)

        # AUTONOMOUS NETWORK BUILDER (additive)
        if lower in ("net", "autonomous-network") or lower.startswith("net ") or lower.startswith("autonomous-network "):
            return self._handle_autonomous_network(cmd)

        # MODULE AUTONOMY FRAMEWORK (additive)
        if lower in ("autonomy", "module-autonomy") or lower.startswith("autonomy ") or lower.startswith("module-autonomy "):
            return self._handle_module_autonomy(cmd)

        # PHASE-2 AGENTS — architecture inspection + task dispatch (additive)
        if lower == "agents" or lower.startswith("agents "):
            return self._handle_agents(cmd)

        # SELF-ENHANCEMENT CYCLE (additive)
        if lower in ("self-enhance", "self enhance") or lower.startswith("self-enhance ") or lower.startswith("self enhance "):
            return self._handle_self_enhance(cmd)

        # META-CONFIDENCE SNAPSHOT / PARSE TREE (additive)
        if lower == "confidence" or lower.startswith("confidence "):
            return self._handle_confidence(cmd)

        # BACKGROUND TRAINER STATUS (additive)
        if lower == "trainer" or lower.startswith("trainer "):
            return self._handle_trainer(cmd)

        # ALE CHECKPOINT / RESUME / BACKTRACK / ANCHOR (additive)
        if lower == "ale" or lower.startswith("ale "):
            return self._handle_ale(cmd)

        # GRADED CURRICULUM — education-system learning progression (additive)
        if lower == "curriculum" or lower.startswith("curriculum "):
            return self._handle_curriculum(cmd)

        # CIVILIZATION (STACA) — multi-agent self-evolution framework (additive)
        if lower in ("civilization", "civ") or lower.startswith("civilization ") or lower.startswith("civ "):
            return self._handle_civilization(cmd)

        # SELF-MONITOR — experience tracking & trend analysis (additive)
        if lower == "self-monitor" or lower.startswith("self-monitor "):
            return self._handle_self_monitor(cmd)

        # HYBRID-SEARCH — multi-model vector search (additive)
        if lower == "hybrid-search" or lower.startswith("hybrid-search "):
            return self._handle_hybrid_qdrant(cmd)

        # MSG LAYER — Meta-Cognitive Self-Governance (additive)
        if lower in ("msg", "meta-cognition", "msg-layer") or \
                lower.startswith("msg ") or lower.startswith("meta-cognition ") or \
                lower.startswith("msg-layer "):
            return self._handle_msg_layer(cmd)

        # BRAIN — Hybrid Brain Architecture status + mode control (additive)
        if lower in ("brain", "brain status", "brain-status") or \
                lower.startswith("brain mode ") or lower.startswith("brain-mode "):
            return self._handle_brain(cmd)

        # QWEN — local copilot / memory manager / coach (additive)
        if lower == "qwen" or lower.startswith("qwen "):
            return self._handle_qwen(cmd)

        # LLAMA3 — Llama 3.2 local copilot / memory manager / coach / tool-caller (additive)
        if lower == "llama3" or lower.startswith("llama3 "):
            return self._handle_llama3(cmd)

        # LOCAL MODEL — switch between model presets (qwen / llama3) (additive)
        if lower == "local-model" or lower.startswith("local-model "):
            return self._handle_local_model(cmd)

        # BACKEND — toggle llama-server URL between local / cloud / custom (additive)
        if lower == "backend" or lower.startswith("backend "):
            return self._handle_backend(cmd)

        # HEAL KB — AI-driven KB health repair with tool calling (additive)
        if lower in ("heal kb", "heal-kb") or lower.startswith("heal kb ") or lower.startswith("heal-kb "):
            return self._handle_heal_kb(cmd)

        # TOOLS — AI tool suite introspection + manual invocation (additive)
        if lower == "tools" or lower.startswith("tools "):
            return self._handle_tools(cmd)

        # KERNEL — NiblitKernel cognitive dashboard (additive)
        if lower == "kernel" or lower.startswith("kernel "):
            return self._handle_kernel(cmd)

        # KNOWLEDGE — tiered KB recall (additive)
        if lower == "knowledge" or lower.startswith("knowledge "):
            return self._handle_knowledge(cmd)

        # SMART KB COMMANDS — think / health / contradictions / prune / consolidate
        if (
            lower.startswith("kb think ")
            or lower.startswith("kb health")
            or lower.startswith("kb contradict")
            or lower in ("kb prune",)
            or lower.startswith("kb consolidate")
            or lower.startswith("think about ")
        ):
            return self._handle_knowledge(cmd)

        # GRAPH-RAG — 3-tiered deterministic Graph-RAG (additive)
        if lower in ("graph-rag", "graph_rag") or lower.startswith("graph-rag ") or lower.startswith("graph_rag "):
            return self._handle_graph_rag(cmd)

        # CHAT COMPLETIONS — conversational engine backed by Graph-RAG
        if lower == "chat" or lower.startswith("chat "):
            return self._handle_chat(cmd)

        # ACADEMIC STUDY — subject-structured study sessions
        if lower == "study" or lower.startswith("study "):
            return self._handle_study(cmd)

        # MEMORY RESET — flush all memory, caches and state files
        if lower == "memory-reset" or lower.startswith("memory-reset "):
            sub = cmd[len("memory-reset"):].strip()
            if self.core and hasattr(self.core, "_cmd_memory_reset"):
                return safe_call(lambda: self.core._cmd_memory_reset(sub))
            return "[memory-reset] Core not initialised."

        # MEMORY DUMP VISIBILITY COMMANDS
        if lower in ("dump visible", "dump invisible", "dump on", "dump off",
                     "memory dump on", "memory dump off",
                     "memory dump visible", "memory dump invisible"):
            return self._handle_memory_dump_visibility(cmd)

        # GITHUB SYNC COMMANDS
        if lower.startswith("github ") or lower == "github":
            return self._handle_github(cmd)

        # BUILD SCANNER COMMANDS + TREE / FILESYSTEM + IMPORT IMPROVEMENTS
        if (lower.startswith("scan build") or lower.startswith("read build")
                or lower in ("build summary", "build path")
                or lower.startswith("tree scan") or lower.startswith("tree read")
                or lower.startswith("tree write") or lower.startswith("tree edit")
                or lower.startswith("import improvements")
                or lower.startswith("deploy improvements")
                or lower.startswith("hot reload improvements")):
            return self._handle_build(cmd)

        # KNOWLEDGE RECALL & ACQUIRED DATA COMMANDS
        if (lower.startswith("recall") or lower.startswith("acquired data")
                or lower.startswith("acquired-data") or lower in (
                    "knowledge stats", "knowledge-stats", "kb stats", "kb-stats",
                    "ale processes", "ale-processes",
                )):
            return self._handle_knowledge(cmd)

        # SLSA COMMANDS
        if lower.startswith("start_slsa"):
            parts = cmd.split(" ", 1)
            topics = parts[1].split(",") if len(parts) > 1 else None
            return slsa_manager.start(topics)

        if lower.startswith("stop_slsa"):
            return slsa_manager.stop()

        if lower.startswith("restart_slsa"):
            parts = cmd.split(" ", 1)
            topics = parts[1].split(",") if len(parts) > 1 else None
            return slsa_manager.restart(topics)

        if lower.startswith(("slsa-status", "status_slsa")):
            return slsa_manager.status()

        # STATUS COMMANDS
        if lower == "version":
            return "Niblit v1.0.0 — autonomous AI system"

        if lower in ("status", "health"):
            mem = 0
            try:
                if hasattr(self.memory, "recent_interactions"):
                    mem = len(safe_call(self.memory.recent_interactions) or [])
                elif self.core and hasattr(self.core, "db"):
                    mem = len(self.core.db.recent_interactions(500))
            except Exception:  # noqa: BLE001
                mem = 0

            autonomous_status = ""
            if self.core and hasattr(self.core, "autonomous_engine"):
                engine = self.core.autonomous_engine
                if engine and engine.running:
                    autonomous_status = " | Autonomous: Running"
                elif engine:
                    autonomous_status = " | Autonomous: Stopped"

            llm_status = ""
            if self.core:
                llm_enabled = getattr(self.core, "llm_enabled", True)
                llm_status = f" | LLM: {'Enabled' if llm_enabled else 'Disabled (research mode)'}"

            return f"{ts} 🧠 Niblit operational. Memory entries: {mem}{autonomous_status}{llm_status}"

        # SHUTDOWN
        if lower in ("shutdown", "exit", "quit"):
            if self.core:
                _threading.Thread(target=safe_call, args=(self.core.shutdown,), daemon=True).start()
            return "Shutdown scheduled."

        # LLM TOGGLE
        if lower.startswith("toggle-llm"):
            if not self.core:
                return "[Error] Core not available"
            state = lower.replace("toggle-llm", "").strip()
            if state in ("on", "true", "1"):
                self.core.llm_enabled = True
                # Resume HFBrain with full chat history reload
                brain = getattr(self.core, "brain", None)
                hf = getattr(brain, "hf_brain", None) if brain else None
                if hf and hasattr(hf, "enable"):
                    hf.enable()
                    mem_status = hf.chat_memory_status() if hasattr(hf, "chat_memory_status") else {}
                    count = mem_status.get("message_count", 0)
                    return (
                        f"✅ LLM resumed. Full chat history reloaded ({count} messages).\n"
                        "The inference provider can see your entire conversation history."
                    )
                return "✅ LLM enabled. Using AI for responses."
            if state in ("off", "false", "0"):
                # Pause HFBrain — preserve chat history
                brain = getattr(self.core, "brain", None)
                hf = getattr(brain, "hf_brain", None) if brain else None
                if hf and hasattr(hf, "disable"):
                    hf.disable()
                self.core.llm_enabled = False
                return (
                    "⏸️ LLM paused. Chat history preserved.\n"
                    "Use 'toggle-llm on' to resume — the AI will remember everything."
                )
            if state == "status":
                brain = getattr(self.core, "brain", None)
                hf = getattr(brain, "hf_brain", None) if brain else None
                if hf and hasattr(hf, "chat_memory_status"):
                    s = hf.chat_memory_status()
                    llm_on = getattr(self.core, "llm_enabled", False)
                    return (
                        f"**LLM Session Status**\n"
                        f"• LLM: {'🟢 Active' if llm_on else '⏸️ Paused'}\n"
                        f"• Chat history: {s.get('message_count', 0)} messages\n"
                        f"• Session: {s.get('session_id', 'unknown')}\n"
                        f"• Paused: {s.get('paused', False)}\n"
                        f"• DB: {s.get('db_path', 'N/A')}"
                    )
                llm_on = getattr(self.core, "llm_enabled", False)
                return f"LLM: {'enabled' if llm_on else 'disabled'}"
            return "Usage: toggle-llm on/off/status"

        # HFBRAIN COMMANDS
        if lower in ("hf-status",) or lower.startswith("hf-enable") or lower.startswith("hf-disable") or lower.startswith("hf-ask"):
            return self._handle_hf_brain(cmd)

        # LLM PROVIDER SWITCH (llm-provider hf | anthropic | ruflo | qwen | status)
        if lower.startswith("llm-provider"):
            return self._handle_llm_provider(cmd)

        # CHAT-MEMORY COMMANDS
        if lower.startswith("chat-memory"):
            return self._handle_chat_memory(cmd)

        # LLM TRAINING AGENT COMMANDS
        if lower.startswith("llm-train"):
            return self._handle_llm_train(cmd)

        # HELP
        if lower in ("help", "commands"):
            return self.help_text()

        # RESEARCH COMMANDS
        if lower.startswith("self-research"):
            query = cmd[len("self-research"):].strip()
            return self._run_research(query) if query else "[Provide research query]"

        if lower.startswith("search "):
            return self._run_research(cmd[len("search "):].strip())

        if lower.startswith("summary "):
            return self._run_research(cmd[len("summary "):].strip())

        # REFLECTION & IDEAS — use direct module access
        if lower.startswith("reflect"):
            topic = cmd[len("reflect"):].strip() or None
            if not (self.core and getattr(self.core, "reflect", None)):
                return "[Reflect module not available]"

            reflect = self.core.reflect
            sub = (topic or "").lower()

            # Sub-command: reflect trading
            if sub in ("trading", "trade", "market"):
                return safe_call(reflect.reflect_on_trading) or "[Trading reflection completed]"

            # Sub-command: reflect all / reflect comprehensive
            if sub in ("all", "comprehensive", "full"):
                return safe_call(reflect.reflect_on_all) or "[Comprehensive reflection completed]"

            # Sub-command: reflect code
            if sub.startswith("code"):
                lang = sub.replace("code", "").strip() or "python"
                return safe_call(reflect.reflect_on_code, lang, lang, "") or "[Code reflection completed]"

            # Default: reflect on supplied text/topic
            # When a plain topic word is given (e.g. "reflect data"), first do a
            # quick research pass so the stored reflection has real content.
            # If no research results come back, fall back to collect_and_summarize.
            if topic and not topic.strip().startswith("Research"):
                # Check if it looks like a short topic keyword rather than a full
                # research/text entry (no whitespace-heavy prose, no newlines)
                is_short_topic = "\n" not in topic and len(topic.split()) <= self._MAX_SHORT_TOPIC_WORDS
                if is_short_topic:
                    research_text = safe_call(self._run_research, topic) or ""
                    if research_text and research_text != f"[No data found for '{topic}']":
                        result = safe_call(reflect.reflect_on_research, topic, research_text)
                        return str(result) if result else "[Reflection completed]"
            return safe_call(reflect.collect_and_summarize, topic) or "[Reflection completed]"

        if lower.startswith("auto-reflect"):
            if self.core and getattr(self.core, "reflect", None):
                events = safe_call(self.memory.recent_interactions, 10) or []
                return safe_call(self.core.reflect.auto_reflect, events)
            return "[Reflect module not available]"

        if lower.startswith("self-idea"):
            prompt = cmd[len("self-idea"):].strip() or "system improvement"
            return self._self_idea_implementation(prompt)

        if lower.startswith("self-implement"):
            plan = cmd[len("self-implement"):].strip()
            if self.core and getattr(self.core, "self_implementer", None):
                implementer = self.core.self_implementer
                if plan and hasattr(implementer, "enqueue_plan"):
                    safe_call(implementer.enqueue_plan, plan)
                    return f"✅ Plan enqueued: {plan[:100]}"
                queue_len = len(getattr(implementer, "queue", []))
                return f"SelfImplementer running. Queue depth: {queue_len}"
            return self._self_idea_implementation(cmd)

        if lower.startswith("self-teach"):
            return self._handle_self_teach(cmd)

        if lower.startswith("idea-implement"):
            return self._handle_idea_implement(cmd)

        if lower.startswith("evolve"):
            # Route evolve commands to core
            if self.core:
                return safe_call(self.core.handle, cmd) or "[Evolve failed]"
            return "[Core not available]"

        # MEMORY & LEARNING
        if lower.startswith("remember "):
            payload = cmd[len("remember "):].strip()
            if ":" in payload and self.core:
                k, v = payload.split(":", 1)
                if not k.strip() or not v.strip():
                    return 'Invalid remember format. Use remember key:value'
                if not callable(getattr(getattr(self.core, 'db', None), 'add_fact', None)):
                    return '[UNAVAILABLE] Canonical memory is not available'
                self.core.db.add_fact(k.strip(), v.strip())
                return f"Saved: {k.strip()}"
            return "Invalid remember format. Use remember key:value"

        if lower.startswith("learn "):
            topic = cmd[len("learn "):].strip()
            if self.core:
                safe_call(self.core.db.queue_learning, topic)
                return f"Learning queued → {topic}"
            return "[Learning queue not available]"

        # IDEAS
        if lower.startswith("ideas "):
            topic = cmd[len("ideas "):].strip()
            return f"Ideas for {topic}: Prototype → Test → Evolve"

        # SELF-HEAL
        if lower.startswith("self-heal"):
            if self.core and getattr(self.core, "self_healer", None):
                return safe_call(self.core.self_healer.run) or "[Error]"
            return "[SelfHeal ERROR] SelfHealer unavailable"

        # TIME
        if lower in ("time", "what time is it", "current time"):
            return timestamp()

        # Personality: natural question detection
        if self.core and hasattr(self.core, 'personality') and self.core.personality:
            try:
                personality_resp = self.core.personality.handle_natural_question(cmd)
                if personality_resp:
                    return personality_resp
            except Exception:
                pass

        # FALLBACK TO CORE
        if self.core:
            return safe_call(self.core.handle, cmd)

        log.warning(f"Unknown command: {cmd}")
        return f"Unknown command: {cmd}"

    # ─────────────────────────────────
    def help_text(self):
        """Return comprehensive help text covering every command in Niblit."""
        registry = getattr(self.core, "command_registry", None) if self.core else None
        if registry is not None:
            context = {"surface": "help"}
            if hasattr(self.core, "_command_registry_snapshot"):
                context.update(self.core._command_registry_snapshot())  # pylint: disable=protected-access
            try:
                registry_help = registry.get_help(context=context, surface="help", include_unavailable=True)
                if isinstance(registry_help, str) and registry_help.strip():
                    return registry_help
            except (AttributeError, TypeError, ValueError) as exc:
                log.debug("Command registry help unavailable, falling back to static help: %s", exc)
        commands = [
            "╔══════════════════════════════════════════════════════════════════════╗",
            "║                     NIBLIT — FULL COMMAND REFERENCE                  ║",
            "╚══════════════════════════════════════════════════════════════════════╝",
            "",
            "=== SELF-AWARENESS ===",
            "what would you improve?      — Hear about improvement plans",
            "what are your limitations?   — Honest weaknesses",
            "how do you feel about yourself? — Self-reflection",
            "what have you learned?       — Learning progress + KB summary",
            "what can you do?             — Capabilities + acquired data counts",
            "how do you work?             — Operational flow, ALE, all processes",
            "ale processes                — Full ALE step-by-step process awareness",
            "",
            "=== ABOUT NIBLIT ===",
            "what are you?                — Learn about Niblit",
            "what have you learned?       — See learning progress + stored facts",
            "what can you do?             — View capabilities",
            "how do you work?             — How I operate",
            "",
            "=== CONVERSATION ===",
            "hi, hello, hey               — Casual greeting",
            "how are you?                 — Check in",
            "thanks                       — Say thank you",
            "",
            "=== KNOWLEDGE RECALL & ACQUIRED DATA ===",
            "recall <topic>               — Search KnowledgeDB for any stored fact",
            "                               (searches: facts, events, interactions, log)",
            "acquired data                — Browse all facts acquired by ALE",
            "acquired data <category>     — Filter: research|ideas|code|compiled|",
            "                               reflection|software_study|implementation|all",
            "knowledge stats              — Full KnowledgeDB summary with ALE breakdown",
            "ale processes                — Explain all 27 ALE steps + module status",
            "  Note: ALL ALE output is stored in KnowledgeDB and is recallable.",
            "",
            "=== INTERNET & RESEARCH ===",
            "search <query>               — Search internet (primary data source)",
            "summary <query>              — Quick summary via internet",
            "self-research <topic>        — Research topic using researcher + internet",
            "research code <lang> [topic] — Research language → feeds CodeGenerator",
            "                               e.g. 'research code python async patterns'",
            "",
            "=== SELF-IMPROVEMENT COMMANDS ===",
            "self-idea <prompt>           — Generate & implement idea via SelfIdeaImplementation",
            "self-implement [plan]        — Enqueue a plan to SelfImplementer",
            "self-teach <topic>           — Teach a topic using SelfTeacher + research",
            "idea-implement [prompt]      — Generate and implement ideas (batch if no prompt)",
            "reflect [topic]              — Reflect on topic (stores in ale_reflection:)",
            "reflect trading              — Reflect on current market state → KB",
            "reflect code [lang]          — Reflect on latest code generation results",
            "reflect all                  — Comprehensive reflection across all subsystems",
            "auto-reflect                 — Auto-reflect on recent interactions + KB facts",
            "",
            "=== AUTO-RESEARCH CONTROL ===",
            "auto-research start   — Start / resume auto-research and the ALE engine",
            "auto-research stop    — Pause auto-research and stop the ALE engine",
            "auto-research status  — Show current research state, active topic, ingest wait",
            "auto-research pause   — Alias for stop",
            "auto-research resume  — Alias for start",
            "  Note: ALE now uses ONE unified research step (all backends simultaneously).",
            "        A new topic query runs every 60 s to allow full KB ingestion.",
            "",
            "=== DYNAMIC TOPIC ENRICHMENT ===",
            "refresh-topics           — Propose & inject fresh research topics via DynamicTopicManager",
            "refresh-topics status    — Show DTM seed count, embedding model, ALE topic-list size",
            "refresh-topics add <t>   — Add a manual seed topic to the DynamicTopicManager",
            "  Note: DynamicTopicManager uses hybrid enrichment (semantic + BM25 + KB mining).",
            "        A BackgroundTopicRefresh thread runs every 10 min automatically.",
            "",
            "=== TRADING BRAIN ===",
            "trading start              — Launch autonomous trading cycle (Binance, every 60 s)",
            "trading stop               — Stop the autonomous trading cycle",
            "trading status             — Show trading brain state (symbol, cycles, last decision)",
            "trading cycle              — Run a single observe→engineer→store→decide pass now",
            "trading pair <SYMBOL>      — Switch to a different trading/currency pair (e.g. ETHUSDT)",
            "trading pair <SYMBOL> <IV> — Switch pair and kline interval  (e.g. SOLUSDT 5m)",
            "  Env vars: BINANCE_API_KEY, BINANCE_API_SECRET,",
            "            TRADING_SYMBOL (default BTCUSDT), TRADING_INTERVAL (default 1m),",
            "            TRADING_CYCLE_SECS (default 60)",
            "",
            "=== REALTIME STREAM (WebSocket Intelligence) ===",
            "stream start [symbol] [interval]  — Start Binance WebSocket kline stream",
            "                                     e.g. 'stream start btcusdt 1m'",
            "stream stop                        — Stop the stream gracefully",
            "stream status                      — Show stream metrics (ticks, closes, decision)",
            "stream intra on                    — Enable tick-level (intra-candle) processing",
            "stream intra off                   — Process closed candles only (default)",
            "  Note: The stream feeds live candles into the full feature engine →",
            "        fused memory (SQLite + Qdrant) → decision engine pipeline.",
            "  Env vars: BINANCE_API_KEY, BINANCE_API_SECRET (optional for public streams)",
            "  Requires: pip install python-binance pandas websockets",
            "  Runner: python run_realtime.py [--symbol BTCUSDT] [--interval 1m] [--intra]",
            "",
            "=== AUTONOMOUS LEARNING ENGINE (ALE) ===",
            "autonomous-learn start              — Start learning (all 29 steps)",
            "autonomous-learn stop               — Stop learning",
            "autonomous-learn status             — View full learning statistics",
            "autonomous-learn code-status        — View programming literacy / code loop",
            "autonomous-learn self-learn         — Run structural self-learn sequence now",
            "autonomous-learn evolve-sequence    — Run structured evolve sequence now",
            "autonomous-learn command-awareness  — Catalogue all commands (Step 13)",
            "autonomous-learn command-exec       — Execute safe diagnostic commands (Step 14)",
            "autonomous-learn topic-seed         — Derive & seed new topics (Step 15)",
            "autonomous-learn serpex-research    — Run unified research step now",
            "autonomous-learn serpex-search <q>  — Live Serpex web search with relevance filter",
            "autonomous-learn add-topic <t>      — Manually add research topic",
            "autonomous-learn add-topics <t1,t2> — Manually add multiple topics",
            "",
            "  ALE Cycle Sequence (steps run 1 → 27 in order):",
            "  Step  1: UnifiedResearch  — ALL backends together (Serpex + SelfResearcher +",
            "                              Searchcode + GitHub + Qdrant) for ONE topic.",
            "                              60 s ingest wait follows — one new query/minute.",
            "  Step  2: Ideas            — SelfIdeaImplementation / IdeaGenerator",
            "  Step  3: Learning         — SelfTeacher internalises research results",
            "  Step  4: Implementation   — SelfImplementer executes enqueued plans",
            "  Step  5: Reflection       — ReflectModule summarises + stores in KB",
            "  Step  6: SLSA             — generates knowledge artifacts",
            "  Step  7: Evolve           — EvolveEngine self-evolves",
            "  Step  8: CodeResearch     — Searchcode + GitHub + researcher → CodeGenerator",
            "  Step  9: CodeGeneration   — idea + implementer produce compilable code",
            "  Step 10: CodeCompilation  — CodeCompiler runs the generated code",
            "  Step 11: CodeReflection   — ReflectModule studies compiled output (30 s wait)",
            "  Step 12: SoftwareStudy    — SoftwareStudier learns via structured sources",
            "  Step 13: CommandAwareness — catalogue all commands → store in KB",
            "  Step 14: CommandExecution — run safe commands autonomously → log results",
            "  Step 15: TopicSeeding     — derive topics from KB → add to ALE + SLSA queue",
            "  Step 16: Reasoning        — ReasoningEngine builds knowledge graph",
            "  Step 17: Metacognition    — evaluate self-knowledge, identify gaps",
            "  Step 18: ImprovementCycle — 10-module improvement (throttled: every 3 cycles)",
            "  Step 19: SelfScan         — BuildScanner reads own source files",
            "  Step 20: GitHubPush       — push generated files (throttled: every 5 cycles)",
            "  Step 21: BinaryStudy      — seed KB with binary/hex/firmware topics",
            "  Step 22: BuildsUpdate     — index builds/ directory",
            "  Step 23: EvolveDeploy     — hot-reload evolved improvements",
            "  Step 24: BrainTraining    — fine-tune brain on research data + KB facts",
            "  Step 25: CognitiveEnhancement — research language/reasoning/chat quality",
            "  Step 26: GitHubCodeDiscovery  — pattern discovery, datasets, refactoring",
            "  Step 27: SearchcodeDiscovery  — searchcode.com code-pattern index",
            "  Step 29: BuildsIntegration    — run builds scripts, NLP-enrich topics/research",
            "",
            "=== BUILDS INTEGRATION (builds/python scripts) ===",
            "builds status           — Show which builds/python scripts are loaded + usage stats",
            "builds list             — List all .py files in the builds/python/ directory",
            "builds run              — Run all loaded builds scripts and display output",
            "builds nlp <text>       — NLP-process text: tokenise, extract keywords, bigrams",
            "builds inspect <path>   — Inspect a binary file (format, size, hexdump preview)",
            "  Scripts integrated: NLP processor, data structures (JSONL+FusedMemory),",
            "                      binary file parser, chat-completion client, data processor",
            "  ALE usage: Step 21 uses binary parser; Steps 22/23 use NLP enrichment;",
            "             Step 29 runs all scripts and seeds NLP keywords as research topics.",
            "",
            "=== QWEN — LOCAL COPILOT / MANAGER / COACH / TRAINER ===",
            "qwen                     — Show Qwen brain status + memory adapter stats",
            "qwen status              — Same as above",
            "qwen memory-summary      — Compact snapshot of what Niblit currently knows",
            "qwen audit-kb            — Qwen reviews all KB facts (rewrites/removes bad ones)",
            "qwen audit-kb dry        — Audit report only — no changes applied",
            "qwen clean-kb            — Alias for audit-kb (applies all fixes)",
            "qwen coach               — Qwen coaching report: gaps, stale facts, next steps",
            "qwen ask <prompt>        — Ask Qwen anything (full structural-aware context)",
            "  Qwen roles: COPILOT (code gen), MANAGER (KB quality), COACH (gaps + advice),",
            "              TRAINER (research synthesis)",
            "",
            "=== LLAMA3 — LOCAL COPILOT / MANAGER / COACH / TOOL-CALLER ===",
            "llama3                   — Show Llama3 brain status + memory adapter stats",
            "llama3 status            — Same as above",
            "llama3 memory-summary    — Compact snapshot of what Niblit currently knows",
            "llama3 audit-kb          — Llama3 reviews all KB facts (rewrites/removes bad ones)",
            "llama3 audit-kb dry      — Audit report only — no changes applied",
            "llama3 clean-kb          — Alias for audit-kb (applies all fixes)",
            "llama3 tool-audit        — KB audit via Llama 3.2 function-calling (structured)",
            "llama3 tool-audit dry    — Tool-audit dry run — no changes applied",
            "llama3 coach             — Llama3 coaching report: gaps, stale facts, next steps",
            "llama3 ask <prompt>      — Ask Llama3 anything (full structural-aware context)",
            "  Llama3 roles: COPILOT (code gen), MANAGER (KB quality), COACH (gaps + advice),",
            "                TOOL-CALLER (function-calling KB edits via llama3 tool-audit)",
            "  Tip: run 'llm-provider llama3' first to activate the Llama 3.2 preset.",
            "",
            "=== SELF-IMPROVEMENTS ===",
            "show improvements            — View 10 improvement modules",
            "run improvement-cycle        — Execute improvement cycle",
            "improvement-status           — View improvement status",
            "",
            "=== SETTINGS ===",
            "toggle-llm off               — Pause LLM (chat history preserved)",
            "toggle-llm on                — Resume LLM (full history reloaded)",
            "toggle-llm status            — Show LLM session & chat memory status",
            "llm-provider qwen            — Set local provider as primary LLM (keeps current local preset)",
            "llm-provider llama3          — Switch local preset to Llama 3.2 and use local provider",
            "llm-provider anthropic       — Set Anthropic Claude as primary LLM",
            "llm-provider ruflo           — Set Ruflo HTTP bridge as primary LLM",
            "llm-provider hf              — Set HuggingFace as primary LLM",
            "llm-provider status          — Show active provider & availability",
            "local-model status           — Show current local model preset + backend details",
            "local-model list             — List local presets and configured model paths",
            "local-model switch qwen      — Switch local preset to Qwen 2.5 0.5B",
            "local-model switch llama3    — Switch local preset to Llama 3.2 1B",
            "backend status               — Show active llama-server URL and mode",
            "backend local                — Switch to local llama-server (127.0.0.1:8080)",
            "backend cloud                — Switch to cloud server URL",
            "backend set <url>            — Switch to any custom llama-server URL",
            "backend list                 — List all named backend URLs",
            "status, health               — System status",
            "time                         — Current time",
            "",
            "=== LLM TRAINING ===",
            "llm-train status             — Show LLM training agent status",
            "llm-train gaps               — Detect knowledge gaps needing training",
            "llm-train run                — Ask LLM to generate training data for gaps",
            "",
            "=== MEMORY MANAGEMENT ===",
            "chat-memory status           — Show LLM chat memory (message count, session)",
            "chat-memory recent           — Show last 5 messages sent to the LLM",
            "chat-memory trim             — Keep only the most recent 200 messages",
            "chat-memory clear            — Delete all LLM chat history",
            "memory-reset                 — Show warning + usage before clearing",
            "memory-reset status          — Preview what will be cleared (dry-run)",
            "memory-reset confirm         — ⚠️  WIPE all memory, ALE state, caches",
            "                               (facts, events, learning_log, SQLite tables,",
            "                                ale_state.json, deployment bridge, research cache,",
            "                                ALE counters, SelfTeacher queue, history)",
            "  Tip: after reset run 'autonomous-learn start' for a clean ALE cycle.",
            "",
            "=== LOOP & OUTPUT CONTROL ===",
            "loop hide / loops hide       — Silence all log output (INFO/WARNING/EVENT etc.)",
            "loop show / loops show       — Restore all log output",
            "loop status / loops status   — Show visibility state + list of active loops",
            "routing show                 — Show routing detail output",
            "routing hide                 — Hide routing detail output",
            "routing status               — Show routing visibility state",
            "dump visible / dump on       — Enable verbose memory dump logging",
            "dump invisible / dump off    — Disable memory dump logging (default)",
            "notifications                — View pending loop notifications",
            "",
            "=== BACKGROUND MANAGEMENT & PARAMETER CONTROL ===",
            "reload_params                — Reload ParameterManager from file/remote",
            "run_selfheal                 — Explicitly trigger self-heal cycle",
            "refresh-topics               — Propose and inject fresh research topics now",
            "refresh-topics status        — Show DynamicTopicManager state",
            "refresh-topics add <topic>   — Add a seed topic for topic enrichment",
            "",
            "=== LEAN CLI / QUANTCONNECT TRADING ENGINE ===",
            "lean status                  — LEAN engine status + installed check",
            "lean login                   — Authenticate with QuantConnect cloud",
            "lean create <name> [sym=SPY] [cash=N] — Create a LEAN algorithm project",
            "lean list                    — List all LEAN projects in workspace",
            "lean delete <name>           — Delete a LEAN project",
            "lean backtest <name> [cloud] — Run a back-test (background daemon thread)",
            "lean live <name> [broker=paper] — Start live trading (background)",
            "lean sweep <n> p=v1,v2 ...   — Parameter grid sweep (background, finds best)",
            "lean params [name]           — Show stored optimal parameter sets",
            "lean jobs                    — Show active LEAN background jobs",
            "",
            "=== LEAN ALGO MANAGER (niblit-lean-algos AI algorithms) ===",
            "lean algo status             — Show signal + deployment status",
            "lean algo signal             — Show current Niblit AI trading signal",
            "lean algo deploy-all         — Deploy all 20 AI algorithms to QC Cloud",
            "lean algo deploy-all dry-run — Preview deployment (no changes)",
            "lean algo projects           — List deployed project IDs",
            "lean algo start <id>         — Start live practice (paper brokerage)",
            "lean algo stop  <id>         — Stop a live algorithm",
            "lean algo results            — Latest Niblit AI Master performance",
            "",
            "=== LEAN DEPLOY ENGINE (QuantConnect REST API) ===",
            "lean deploy status           — Show credentials + available commands",
            "lean deploy projects         — List cloud projects",
            "lean deploy create <name>    — Create a new cloud project",
            "lean deploy compile <id>     — Compile a cloud project",
            "lean deploy backtest <id>    — Launch a cloud backtest",
            "lean deploy backtests <id>   — List backtests for a project",
            "lean deploy live-list        — List all live algorithm deployments",
            "lean deploy live-read <pid> <did> — Read live algorithm status",
            "lean deploy live-stop <id>   — Stop a live algorithm",
            "lean deploy liquidate <id>   — Liquidate all positions",
            "lean deploy templates        — List available algorithm templates",
            "lean deploy generate <tmpl> <name> [symbol=X] [fast=N] [slow=N]",
            "lean deploy quick <tmpl> <name> [brokerage=PaperBrokerage]",
            "lean deploy monitor <pid> <did> — Start live monitoring thread",
            "lean deploy orders <pid>     — List live algorithm orders",
            "",
            "=== MULTI-PROVIDER FREE MARKET DATA ===",
            "market status                — Show provider availability + API key status",
            "market overview [sym ...]    — Quick price overview (yfinance, no key needed)",
            "market fetch <symbol> [provider=yfinance] [interval=1d] [bars=50]",
            "market multi <s1,s2,...> [provider] [interval] [bars]",
            "market info <symbol>         — Yahoo Finance fundamentals",
            "market oanda-candles <instr> [interval=H1] [bars=100]",
            "market oanda-account         — OANDA account summary",
            "market oanda-order <instr> <units>",
            "market oanda-instruments     — List OANDA forex/CFD/index instruments",
            "market ccxt-exchanges        — List all CCXT exchange IDs",
            "market ccxt-tickers [exchange=binance]",
            "market alpaca-account        — Alpaca account info",
            "market alpaca-order <sym> <qty> [side=buy]",
            "",
            "=== TRADING STUDY / REFLECT / METACOGNITION ===",
            "trading study status         — Study engine status",
            "trading study brain          — Study last TradingBrain cycle",
            "trading study market [syms]  — Market snapshot study",
            "trading study lean <name>    — Study LEAN backtest results",
            "trading study live <deployId> — Study live algorithm status",
            "trading study deep           — Full deep study session",
            "trading study journal [n=50] — Analyse trade journal",
            "trading study meta           — Metacognition self-assessment",
            "trading study auto-start [interval=300]",
            "trading study auto-stop",
            "trading study log <sym> <side> <price> <qty> [pnl=N]",
            "",
            "=== PHASE-2 AGENT ARCHITECTURE ===",
            "agents                       — Show all registered Phase-2 agents + metrics",
            "agents list                  — Same as above",
            "agents submit <type> [k=v]   — Enqueue a task for a named agent type",
            "  agent types: plan, research, code_generation, testing, reflection,",
            "               architecture_analysis, code_review, refactor_plan",
            "agents pending               — Show pending task queue depth",
            "",
            "=== SELF-ENHANCEMENT CYCLE ===",
            "self-enhance                 — Trigger an autonomous self-improvement cycle",
            "self-enhance <goal>          — Self-enhance with a specific goal",
            "",
            "=== META-CONFIDENCE TRACKING (additive) ===",
            "confidence                   — Overall meta-confidence snapshot",
            "confidence snapshot          — Same as above",
            "confidence tree              — Full parse tree by category (JSON)",
            "confidence rich              — Extended evaluation with provenance",
            "",
            "=== FILTERED SWING TRADER V3 (additive) ===",
            "trading swing status         — FilteredSwingTraderV3 strategy status",
            "trading swing legs [N]       — Last N trade legs (default 10)",
            "trading swing explain        — Explain last entry signal",
            "",
            "=== BACKGROUND TRAINER (additive) ===",
            "trainer                      — BackgroundTrainer daemon status",
            "trainer status               — Same as above",
            "",
            "=== ALE PERSISTENT STATE / RESUME / BACKTRACK (additive) ===",
            "ale                          — ALE checkpoint status",
            "ale status                   — Same as above",
            "ale checkpoint               — Force-save current ALE state now",
            "ale resume                   — Restore ALE from saved checkpoint",
            "ale anchor <tag>             — Create a named state snapshot",
            "ale restore <tag>            — Restore ALE to a named anchor",
            "ale anchors                  — List all saved anchors",
            "ale backtrack [N]            — Step back N steps in history (default 1)",
            "ale pause                    — Pause cycle before next step",
            "ale resume-cycle             — Resume a paused cycle",
            "ale history [N]              — Show last N step results (default 20)",
            "ale incomplete               — List steps incomplete at last shutdown",
            "",
            "=== LIVE UPDATE & UPGRADE ===",
            "reload <module.name>         — Hot-reload a module without restarting",
            "upgrade                      — Reload all modules changed on disk",
            "update-history               — Show recent update/reload history",
            "",
            "=== STRUCTURAL SELF-AWARENESS (INTROSPECTION) ===",
            "my structure  / sa-structure  — Full component inventory",
            "my threads    / sa-threads    — All active Python threads",
            "my loops      / sa-loops      — Background loop status",
            "my modules    / sa-modules    — Loaded modules list",
            "my commands   / sa-commands   — All registered commands",
            "dashboard     / sa-dashboard  — Full runtime dashboard",
            "operational flow / sa-flow    — How my loops and routing work",
            "resource usage   / sa-resources — RAM, CPU, uptime",
            "sa-scripts                    — Runtime scripts and automation status",
            "sa-awareness                  — All structural awareness in one view",
            "",
            "=== DEV AGENT ===",
            "dev-agent status              — Dev-agent status snapshot",
            "dev-agent runtime             — Dev-agent runtime status",
            "dev-agent providers           — Dev-agent providers/tooling overview",
            "dev-agent architecture        — Dev-agent architecture report",
            "dev-agent analyze <task>      — Analyze task and produce plan",
            "dev-agent approve <id>        — Approve staged mutation",
            "dev-agent execute <id>        — Execute approved mutation",
            "dev-agent rollback [id]       — Roll back latest/specified mutation",
            "",
            "=== CODE GENERATION ===",
            "generate code <lang> [tpl] [key=val ...]",
            "                             — Generate code (python/bash/js/html/css/sql/json)",
            "code templates [lang]        — List available templates",
            "study language <lang>        — Learn best practices for a language",
            "",
            "=== CODE COMPILER / EXECUTOR ===",
            "run code <language> <code>   — Execute code inline (python/bash/js)",
            "validate <language> <code>   — Check syntax without running",
            "execute file <path>          — Execute a script file",
            "available languages          — Show supported compile/run languages",
            "",
            "=== FILE MANAGER ===",
            "read file <path>             — Read and display a file",
            "write file <path> <content>  — Write content to a file",
            "list files [dir]             — List files in a directory",
            "file environment             — Show filesystem environment info",
            "",
            "=== SOFTWARE STUDY ===",
            "study software <category>    — Study a software category in depth (uses internet)",
            "software categories          — List all software categories",
            "analyze architecture <name>  — Analyze an architecture pattern",
            "design software <desc>       — Generate a software design outline",
            "what have i studied          — Show what I've studied this session",
            "",
            "=== EVOLUTION ENGINE ===",
            "evolve                       — Run one self-evolution step",
            "evolve start                 — Start background continuous evolution",
            "evolve stop                  — Stop background evolution",
            "evolve status                — Show evolution status + available modules",
            "evolve history               — Show recent evolution steps",
            "",
            "=== INTELLIGENT REASONING ===",
            "reasoning                    — Show reasoning engine status",
            "reasoning status             — Show reasoning engine status",
            "reasoning build              — Build knowledge graph from KnowledgeDB facts",
            "reasoning chain <concept>    — Trace logical chain from a concept",
            "reasoning infer              — Infer new knowledge from the graph",
            "",
            "=== AGENTIC WORKFLOWS ===",
            "agentic                      — Show agentic workflow module status",
            "agentic list                 — List all registered workflows",
            "agentic run <name> [key=val] — Execute a named workflow with optional context",
            "  Built-in workflows: research_and_summarise, goal_decomposition,",
            "                      self_improvement_cycle",
            "",
            "=== ENTERPRISE UTILITY ===",
            "enterprise                   — Full operational summary (health + SLA + audit)",
            "enterprise health            — Component health report",
            "enterprise audit [N]         — Last N audit log entries (default: 10)",
            "enterprise sla               — SLA metrics for all tracked operations",
            "",
            "=== MULTIMODAL INTELLIGENCE ===",
            "multimodal                   — Module status and breakdown",
            "multimodal process <content> — Auto-detect modality and describe content",
            "multimodal process <mod> <c> — Force modality: text|code|json|numeric",
            "",
            "=== COLLABORATIVE SYSTEMS ===",
            "collab                       — Collaboration status and peer list",
            "collab register <name> [caps]— Register a peer system",
            "collab request <peer> <topic>— Request knowledge from a peer",
            "",
            "=== GITHUB SYNC ===",
            "github status                — Show GitHub sync state",
            "github push                  — Push generated/evolved files to GitHub",
            "github pull                  — Pull latest changes from GitHub",
            "github log                   — Show recent GitHub sync history",
            "",
            "=== BUILD SCANNER & TREE ===",
            "scan build                   — Scan own source files for self-knowledge",
            "read build                   — Read a specific build file",
            "read build file <name>       — Read a specific build file (explicit form)",
            "build summary                — Summarise the builds/ directory",
            "build path                   — Show the active build output path",
            "tree scan <path>             — Scan a filesystem path",
            "tree read <path>             — Read a file at a path",
            "tree write <path> <content>  — Write content to a path",
            "tree edit <path> <content>   — Edit an existing file at a path",
            "",
            "=== HOT RELOAD / IMPROVEMENTS ===",
            "import improvements          — Import evolved improvements into memory",
            "deploy improvements          — Hot-reload evolved improvements live",
            "hot reload improvements      — Alias for deploy improvements",
            "deploy-bridge [status|save|load] — Deployment bridge state control",
            "autonomous-network [status|start|stop|reflect] — Network autonomy control",
            "module-autonomy [status|start|stop|module <name>] — Module autonomy control",
            "coherence                    — Temporal coherence status",
            "",
            "=== PERSONALITY & NOTIFICATIONS ===",
            "what do you think about <X>  — Niblit's opinion on a topic",
            "study my code [module]       — Describe architecture or a specific module",
            "describe my architecture     — Full architecture description",
            "",
            "=== GAME ENGINE ===",
            "game status                  — Game engine status + loaded entities",
            "game list                    — List active entities in the world",
            "game add <name> [x=N] [y=N] [vx=N] [vy=N]",
            "                             — Add an entity to the world",
            "game remove <name>           — Remove an entity",
            "game step [N]                — Advance simulation N ticks (default 1)",
            "game reset                   — Clear world and reset score/ticks",
            "game save [path]             — Serialise world state to JSON",
            "game load <path>             — Restore world state from JSON",
            "game log [N]                 — Show last N simulation events",
            "game score [+N]              — Display score or add N points",
            "game play <template>         — Load a built-in template game",
            "  templates: pong, gravity, adventure",
            "game action <entity> k=v     — Apply action to an entity (e.g. vx=100)",
            "",
            "=== UNIVERSAL FILE MANAGER ===",
            "file status                  — File manager status + handler availability",
            "file formats                 — List all registered file format handlers",
            "file detect <path>           — Detect file type and best handler",
            "file read <path>             — Read and display any file",
            "file write <path> <content>  — Write content to a file (creates/overwrites)",
            "file edit <path> OLD==>NEW   — Replace text inside a file",
            "file execute <path> [args]   — Execute a script (.py/.js/.sh)",
            "  Supported read: txt, json, csv, yaml, pdf, docx, xlsx, png, wav, zip, iso, ...",
            "",
            "=== CIVILIZATION (STACA) ===",
            "civilization                 — Status overview of the multi-agent civilization",
            "civilization status          — Same as above",
            "civilization cycle           — Run one manual civilization cycle",
            "civilization agents          — List active agents and their roles",
            "civilization evolve          — Trigger one population evolution step",
            "civilization top             — Show top agents by reputation score",
            "civilization findings        — Show accumulated research insights",
            "",
        ]

        registry = getattr(getattr(self, "core", None), "command_registry", None)
        if registry and hasattr(registry, "list_commands"):
            curated_help = "\n".join(commands).lower()
            missing = []
            for metadata in registry.list_commands():
                prefix = getattr(metadata, "prefix", "").strip()
                if not prefix:
                    continue
                marker = f"\n{prefix.lower()} "
                if marker in curated_help or marker.rstrip() in curated_help:
                    continue
                desc = getattr(metadata, "description", "") or "Registered command"
                missing.append(f"{prefix:<34} — {desc}")
            if missing:
                commands.extend([
                    "--- LIVE REGISTERED COMMANDS (NEW / MISSING FROM CURATED HELP) ---",
                    *missing,
                    "",
                ])
        return "\n".join(commands)


if __name__ == "__main__":
    import sys, os, logging
    logging.basicConfig(level=logging.WARNING)
    print("=== NiblitRouter standalone shell ===")
    print("Type 'help' for commands, 'exit' to quit.\n")
    try:
        from niblit_memory import MemoryManager
        from niblit_brain import NiblitBrain
        _mem = MemoryManager()
        _brain = NiblitBrain(_mem)
    except Exception as _e:
        print(f"[WARN] Brain/memory unavailable ({_e}), router running in reduced mode.")
        _mem = None
        _brain = None

    router = NiblitRouter(brain=_brain, memory=_mem)

    while True:
        try:
            user_input = input("You: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nBye.")
            break
        if not user_input:
            continue
        if user_input.lower() in ("exit", "quit"):
            print("Bye.")
            break
        try:
            response = router.process(user_input)
            if isinstance(response, dict):
                import json
                print("Niblit:", json.dumps(response, indent=2, default=str))
            else:
                print("Niblit:", response)
        except Exception as e:
            print(f"[ERROR] {e}")
