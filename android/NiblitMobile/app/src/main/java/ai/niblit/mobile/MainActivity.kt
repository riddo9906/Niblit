package ai.niblit.mobile

import android.app.Activity
import android.app.DownloadManager
import android.animation.AnimatorSet
import android.animation.ObjectAnimator
import android.animation.ValueAnimator
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.RadialGradient
import android.graphics.Shader
import android.graphics.PorterDuff
import android.graphics.drawable.ColorDrawable
import android.view.ViewGroup
import android.view.animation.AccelerateDecelerateInterpolator
import android.app.AlertDialog
import android.os.Bundle
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.webkit.CookieManager
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.*
import org.json.JSONArray
import org.json.JSONObject
import java.net.URI
import java.net.URL
import java.util.concurrent.Executors
import javax.net.ssl.HttpsURLConnection

/** Android control frontend: private desktop gateway, native inference, runtime doctor and governed demo actions. */
private val DESKTOP_UI_HOST: String = BuildConfig.GATEWAY_HOST
private val DESKTOP_UI_PORT: Int = BuildConfig.GATEWAY_PORT
private val DESKTOP_UI_URL: String = "https://$DESKTOP_UI_HOST:$DESKTOP_UI_PORT/"
private const val TAB_HOME = 0
private const val TAB_CHAT = 1
private const val TAB_AGENTS = 2
private const val TAB_MARKETS = 3
private const val TAB_DOCTOR = 4
private const val TAB_SETTINGS = 5
private data class SurfaceStyle(val color: Int, val radius: Int)

class MainActivity : Activity() {
    private val work = Executors.newSingleThreadExecutor()
    private var token: String? = null
    private var isAdmin = false
    private var proposalId: String? = null
    private var proposalHash: String? = null
    private var sessionId: String? = null
    private var operatorName: String = "mobile-operator"
    private var venueIntentId: String? = null
    private var venueIntentHash: String? = null
    private var busy = false
    private var glassMode = true
    private var uiTransparency = 30
    private val rememberedSession by lazy { RememberedSession(this) }
    @Volatile private var activeOperations = 0
    private var pulseAnimator: AnimatorSet? = null
    private var lastManifestId: String? = null
    private var currentActivityState = "idle"
    private lateinit var logoView: ImageView
    private lateinit var watermarkLogoView: ImageView
    private lateinit var providerStatus: TextView
    private lateinit var agentsStatus: TextView
    private lateinit var doctorSummary: TextView
    private lateinit var doctorChecks: LinearLayout
    private lateinit var doctorRepairButton: Button
    private val providerButtons = mutableMapOf<String, Button>()
    private var rootFrame: FrameLayout? = null
    private var desktopWebView: WebView? = null
    private val history = mutableListOf<Pair<String, String>>()
    private val modelIds = mutableListOf("qwen2.5-coder-3b")
    private val markets = mutableListOf<String>()

    private val bg = Color.rgb(8, 18, 28)
    private val card = Color.rgb(19, 34, 46)
    private val inset = Color.rgb(30, 48, 60)
    private val cyan = Color.rgb(35, 222, 204)
    private val white = Color.rgb(242, 248, 255)
    private val muted = Color.rgb(160, 182, 194)
    private val violet = Color.rgb(173, 150, 250)

    private lateinit var banner: TextView
    private lateinit var homeStatus: TextView
    private lateinit var sessionStatus: TextView
    private lateinit var accountStatus: TextView
    private lateinit var hostInput: EditText
    private lateinit var usernameInput: EditText
    private lateinit var passwordInput: EditText
    private lateinit var confirmInput: EditText
    private lateinit var workspaceAck: CheckBox
    private lateinit var modelSpinner: Spinner
    private lateinit var messages: LinearLayout
    private lateinit var prompt: EditText
    private lateinit var send: Button
    private lateinit var marketSpinner: Spinner
    private lateinit var marketDetails: TextView
    private lateinit var venueStatus: TextView
    private lateinit var venuePositions: TextView
    private lateinit var venueTrade: TextView
    private lateinit var advisoryText: TextView
    private lateinit var tradeStatus: TextView
    private lateinit var symbol: EditText
    private lateinit var volume: EditText
    private lateinit var minutes: EditText
    private lateinit var entries: EditText
    private lateinit var positions: EditText
    private lateinit var riskPercent: EditText
    private lateinit var riskCash: EditText
    private val tabs = mutableListOf<View>()
    private val nav = mutableListOf<LinearLayout>()

    private fun dp(px: Int) = (px * resources.displayMetrics.density + .5f).toInt()

    private fun rounded(color: Int = card, radius: Int = 17) = GradientDrawable().apply {
        val alpha = (255 - (uiTransparency * 2)).coerceIn(75, 255)
        val resolved = if (glassMode && color != cyan && color != bg) {
            Color.argb(alpha, Color.red(color), Color.green(color), Color.blue(color))
        } else color
        setColor(resolved)
        cornerRadius = dp(radius).toFloat()
        setStroke(dp(1), if (color == cyan) Color.argb(110, 255, 255, 255) else Color.argb(34, 190, 220, 235))
    }

    private fun surface(view: View, color: Int, radius: Int) {
        view.tag = SurfaceStyle(color, radius)
        view.background = rounded(color, radius)
    }

    private fun applyGlassMode(view: View) {
        val style = view.tag as? SurfaceStyle
        if (style != null) view.background = rounded(style.color, style.radius)
        if (view is ViewGroup) {
            for (index in 0 until view.childCount) applyGlassMode(view.getChildAt(index))
        }
    }
    private fun text(value: String, size: Int = 14, bold: Boolean = false,
                     color: Int = white): TextView = TextView(this).apply {
        this.text = value
        textSize = size.toFloat()
        setTextColor(color)
        setPadding(0, dp(5), 0, dp(5))
        if (bold) typeface = Typeface.DEFAULT_BOLD
    }

    private fun field(hint: String, initial: String = "", number: Boolean = false) = EditText(this).apply {
        this.hint = hint
        setText(initial)
        textSize = 15f
        setTextColor(white)
        setHintTextColor(muted)
        surface(this, inset, 13)
        setPadding(dp(14), dp(11), dp(14), dp(11))
        if (number) inputType = InputType.TYPE_CLASS_NUMBER or InputType.TYPE_NUMBER_FLAG_DECIMAL
    }

    private fun button(title: String, secondary: Boolean = false) = Button(this).apply {
        text = title
        isAllCaps = false
        textSize = 13f
        setTextColor(if (secondary) white else bg)
        surface(this, if (secondary) inset else cyan, 13)
        minHeight = dp(46)
        minimumHeight = dp(46)
        elevation = 0f
    }

    private fun column() = LinearLayout(this).apply {
        orientation = LinearLayout.VERTICAL
    }

    private fun page() = column().apply {
        setPadding(dp(18), dp(14), dp(18), dp(34))
    }

    private fun panel() = column().apply {
        surface(this, card, 17)
        setPadding(dp(16), dp(15), dp(16), dp(15))
    }

    private fun append(parent: LinearLayout, view: View, top: Int = 10) {
        parent.addView(view, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(top) })
    }

    private fun heading(parent: LinearLayout, name: String, caption: String) {
        append(parent, text(name, 23, true), 8)
        append(parent, text(caption, 13, false, muted), 0)
    }

    private fun scroll(child: LinearLayout) = ScrollView(this).apply {
        isFillViewport = true
        addView(child)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.statusBarColor = Color.rgb(8, 12, 20)
        window.navigationBarColor = Color.rgb(8, 12, 20)
        window.setSoftInputMode(android.view.WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE)

        // Android is a responsive client of the exact desktop React frontend.
        // The HTTPS endpoint is tailnet-only and its Vite proxy routes API calls
        // to the same Core/Cloud services used by the desktop UI.
        val root = FrameLayout(this).apply { setBackgroundColor(Color.rgb(8, 12, 20)) }
        val web = WebView(this)
        desktopWebView = web
        web.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = false
            allowFileAccess = false
            allowContentAccess = false
            javaScriptCanOpenWindowsAutomatically = false
            setSupportMultipleWindows(false)
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            safeBrowsingEnabled = true
            loadsImagesAutomatically = true
            cacheMode = WebSettings.LOAD_DEFAULT
        }
        web.isVerticalScrollBarEnabled = false
        web.isHorizontalScrollBarEnabled = false
        // A generated document is downloaded by Android, not rendered by the
        // WebView. Only a same-origin artifact link is accepted, and the page's
        // own short-lived grant cookie carries the authorization; no token is
        // ever placed in the URL or in app storage.
        CookieManager.getInstance().setAcceptCookie(true)
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false)
        web.setDownloadListener { url, _, contentDisposition, mimeType, _ ->
            enqueueArtifactDownload(url, contentDisposition, mimeType)
        }
        web.webChromeClient = WebChromeClient()
        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val uri = request.url
                return uri.scheme != "https" ||
                    uri.host != DESKTOP_UI_HOST ||
                    uri.port != DESKTOP_UI_PORT
            }
            override fun onReceivedError(
                view: WebView,
                request: WebResourceRequest,
                error: android.webkit.WebResourceError
            ) {
                if (request.isForMainFrame) {
                    Toast.makeText(this@MainActivity,
                        "Niblit desktop frontend unavailable. Connect Tailscale and retry.",
                        Toast.LENGTH_LONG).show()
                }
            }
        }
        root.addView(web, FrameLayout.LayoutParams(-1, -1))
        val loading = ProgressBar(this).apply { isIndeterminate = true }
        root.addView(loading, FrameLayout.LayoutParams(dp(44), dp(44), Gravity.CENTER))
        web.webChromeClient = object : WebChromeClient() {
            override fun onProgressChanged(view: WebView, progress: Int) {
                loading.visibility = if (progress >= 100) View.GONE else View.VISIBLE
            }
        }
        setContentView(root)
        web.loadUrl(DESKTOP_UI_URL)
    }

    override fun onBackPressed() {
        val web = desktopWebView
        if (web?.canGoBack() == true) web.goBack() else super.onBackPressed()
    }

    /** Hand a generated PDF to DownloadManager, then open it in a PDF viewer. */
    private fun enqueueArtifactDownload(url: String, contentDisposition: String?, mimeType: String?) {
        val uri = runCatching { Uri.parse(url) }.getOrNull()
        val allowed = uri != null && uri.scheme == "https" && uri.host == DESKTOP_UI_HOST &&
            uri.port == DESKTOP_UI_PORT && uri.path?.startsWith("/api/artifacts/") == true
        if (!allowed) {
            Toast.makeText(this, "Download refused: not a Niblit artifact link.", Toast.LENGTH_LONG).show()
            return
        }
        val name = contentDisposition
            ?.substringAfter("filename=", "")
            ?.trim('"', ' ', ';')
            ?.takeIf { it.isNotBlank() && !it.contains('/') && !it.contains('\\') }
            ?: "niblit-artifact.pdf"
        val request = DownloadManager.Request(uri)
            .setMimeType(if (mimeType.isNullOrBlank()) "application/pdf" else mimeType)
            .setTitle(name)
            .setDescription("Niblit generated document")
            .setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
            .setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name)
            .setAllowedOverMetered(true)
        CookieManager.getInstance().getCookie(url)?.let { request.addRequestHeader("Cookie", it) }
        try {
            (getSystemService(Context.DOWNLOAD_SERVICE) as DownloadManager).enqueue(request)
            Toast.makeText(this, "Downloading $name", Toast.LENGTH_SHORT).show()
        } catch (exc: Exception) {
            Toast.makeText(this, "Download could not start.", Toast.LENGTH_LONG).show()
        }
    }

    private val artifactReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            if (intent.action != DownloadManager.ACTION_DOWNLOAD_COMPLETE) return
            val id = intent.getLongExtra(DownloadManager.EXTRA_DOWNLOAD_ID, -1L)
            val manager = context.getSystemService(Context.DOWNLOAD_SERVICE) as DownloadManager
            val uri = runCatching { manager.getUriForDownloadedFile(id) }.getOrNull() ?: return
            val open = Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(uri, "application/pdf")
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            try {
                startActivity(open)
            } catch (exc: Exception) {
                Toast.makeText(context, "No PDF viewer installed; the file is in Downloads.",
                    Toast.LENGTH_LONG).show()
            }
        }
    }

    override fun onResume() {
        super.onResume()
        val filter = IntentFilter(DownloadManager.ACTION_DOWNLOAD_COMPLETE)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(artifactReceiver, filter, Context.RECEIVER_NOT_EXPORTED)
        } else {
            @Suppress("UnspecifiedRegisterReceiverFlag")
            registerReceiver(artifactReceiver, filter)
        }
        desktopWebView?.onResume()
    }

    override fun onPause() {
        runCatching { unregisterReceiver(artifactReceiver) }
        desktopWebView?.onPause()
        super.onPause()
    }

    override fun onDestroy() {
        desktopWebView?.apply {
            stopLoading()
            webChromeClient = null
            webViewClient = WebViewClient()
            destroy()
        }
        desktopWebView = null
        pulseAnimator?.cancel()
        token = null
        history.clear()
        work.shutdownNow()
        super.onDestroy()
    }

    private fun showTab(index: Int) {
        if (index !in tabs.indices) return
        for (i in tabs.indices) {
            tabs[i].visibility = if (i == index) View.VISIBLE else View.GONE
            nav[i].background = rounded(if (i == index) Color.rgb(27, 190, 177) else inset, 15)
            val activeColor = if (i == index) bg else muted
            (nav[i].getChildAt(0) as? TextView)?.setTextColor(activeColor)
            (nav[i].getChildAt(1) as? TextView)?.setTextColor(activeColor)
            nav[i].isSelected = i == index
            if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.R) {
                nav[i].stateDescription = if (i == index) "Selected" else "Not selected"
            }
        }
    }

    private fun setActivityState(state: String) {
        currentActivityState = state
        val tint = when (state) {
            "busy", "boot" -> cyan
            "success" -> Color.rgb(78, 224, 142)
            "failure" -> Color.rgb(255, 75, 92)
            else -> cyan
        }
        logoView.setColorFilter(tint, PorterDuff.Mode.SRC_IN)
        pulseAnimator?.cancel()
        val duration = when (state) {
            "boot" -> 520L
            "busy" -> (650L - (activeOperations.coerceAtMost(4) * 95L)).coerceAtLeast(270L)
            "failure" -> 720L
            "success" -> 1450L
            else -> 2200L
        }
        val scaleX = ObjectAnimator.ofFloat(logoView, "scaleX", 1f, 1.11f, 1f).apply {
            this.duration = duration; repeatCount = ValueAnimator.INFINITE; repeatMode = ValueAnimator.RESTART
            interpolator = AccelerateDecelerateInterpolator()
        }
        val scaleY = ObjectAnimator.ofFloat(logoView, "scaleY", 1f, 1.11f, 1f).apply {
            this.duration = duration; repeatCount = ValueAnimator.INFINITE; repeatMode = ValueAnimator.RESTART
            interpolator = AccelerateDecelerateInterpolator()
        }
        val alpha = ObjectAnimator.ofFloat(logoView, "alpha", 0.78f, 1f, 0.86f).apply {
            this.duration = duration; repeatCount = ValueAnimator.INFINITE; repeatMode = ValueAnimator.RESTART
        }
        val watermarkAlpha = ObjectAnimator.ofFloat(watermarkLogoView, "alpha", 0.025f, 0.065f, 0.025f).apply {
            this.duration = duration * 2; repeatCount = ValueAnimator.INFINITE; repeatMode = ValueAnimator.RESTART
        }
        val watermarkScaleX = ObjectAnimator.ofFloat(watermarkLogoView, "scaleX", 0.94f, 1.035f, 0.94f).apply {
            this.duration = duration * 2; repeatCount = ValueAnimator.INFINITE; repeatMode = ValueAnimator.RESTART
        }
        val watermarkScaleY = ObjectAnimator.ofFloat(watermarkLogoView, "scaleY", 0.94f, 1.035f, 0.94f).apply {
            this.duration = duration * 2; repeatCount = ValueAnimator.INFINITE; repeatMode = ValueAnimator.RESTART
        }
        pulseAnimator = AnimatorSet().apply {
            playTogether(scaleX, scaleY, alpha, watermarkAlpha, watermarkScaleX, watermarkScaleY)
            start()
        }
    }

    private fun showBootAnimation(root: FrameLayout) {
        val overlay = FrameLayout(this).apply {
            setBackgroundColor(bg)
            elevation = dp(24).toFloat()
        }
        val content = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
        }
        val bootLogo = ImageView(this).apply {
            setImageResource(R.drawable.ic_niblit_windows)
            scaleType = ImageView.ScaleType.FIT_CENTER
            setColorFilter(cyan, PorterDuff.Mode.SRC_IN)
        }
        content.addView(bootLogo, LinearLayout.LayoutParams(dp(112), dp(112)))
        content.addView(text("NIBLIT", 25, true), LinearLayout.LayoutParams(-2, -2))
        content.addView(text("Neural Integrated Baseline", 12, false, muted))
        overlay.addView(content, FrameLayout.LayoutParams(-1, -1, Gravity.CENTER))
        root.addView(overlay, FrameLayout.LayoutParams(-1, -1))
        val x = ObjectAnimator.ofFloat(bootLogo, "scaleX", 0.72f, 1.12f, 1f).apply { duration = 1050L }
        val y = ObjectAnimator.ofFloat(bootLogo, "scaleY", 0.72f, 1.12f, 1f).apply { duration = 1050L }
        AnimatorSet().apply { playTogether(x, y); start() }
        overlay.animate().alpha(0f).setStartDelay(1050L).setDuration(420L).withEndAction {
            root.removeView(overlay)
            setActivityState("idle")
        }.start()
    }
    private fun buildHome() = page().apply {
        val hero = panel().apply {
            surface(this, Color.rgb(16, 56, 65), 21)
            addView(text("NIBLIT  •  Niblit", 11, true, cyan))
            addView(text("Welcome to Niblit", 25, true))
            addView(text("Your AI, connected devices, market intelligence and desktop control centre.", 13, false, muted))
        }
        append(this, hero)
        homeStatus = text("Sign in to see your desktop's live status.", 15, true, cyan)
        append(this, panel().apply {
            addView(text("DESKTOP CONNECTION", 11, true, muted))
            addView(homeStatus)
        })
        append(this, panel().apply {
            addView(text("✦  AI CHAT & MEMORY", 15, true, cyan))
            addView(text("Choose your local LLM and continue conversations securely.", 13, false, muted))
            addView(button("Open AI Chat").apply { setOnClickListener { showTab(TAB_CHAT) } })
        })
        append(this, panel().apply {
            addView(text("◈  MARKET DESK & MT5", 15, true, cyan))
            addView(text("Monitor instruments, review demo trade settings and manage session activation.", 13, false, muted))
            addView(button("Open Market Desk").apply { setOnClickListener { showTab(TAB_MARKETS) } })
        })
        append(this, panel().apply {
            addView(text("AGENT AND CAPABILITY HUB", 14, true, cyan))
            addView(text("Inspect Niblit's connected runtime subsystems.", 12, false, muted))
            addView(button("Open Agents", true).apply { setOnClickListener { showTab(TAB_AGENTS) } })
        })
        append(this, panel().apply {
            addView(text("SYSTEM DOCTOR", 14, true, cyan))
            addView(text("Run diagnostics, inspect process identity and apply verified safe repairs.", 12, false, muted))
            addView(button("Open Doctor", true).apply { setOnClickListener { showTab(TAB_DOCTOR); refreshDoctor() } })
        })
        append(this, button("↻ Refresh system & session status", true).apply { setOnClickListener { refreshHome() } })
    }

    private fun buildChat() = page().apply {
        heading(this, "Niblit AI", "Native GGUF inference · connected to your Windows desktop")
        append(this, panel().apply {
            addView(text("HYBRID MODEL ROUTER", 11, true, cyan))
            val providers = LinearLayout(this@MainActivity).apply { orientation = LinearLayout.HORIZONTAL }
            for (name in listOf("Niblit", "OpenAI", "Gemini", "Claude")) {
                val choice = button(name, name != "Niblit").apply {
                    textSize = 10f
                    minWidth = 0
                    isEnabled = name == "Niblit"
                }
                providerButtons[name] = choice
                providers.addView(choice, LinearLayout.LayoutParams(0, dp(42), 1f).apply {
                    leftMargin = dp(2); rightMargin = dp(2)
                })
            }
            addView(providers)
            providerStatus = text("Niblit Native · desktop Vulkan GGUF", 12, true, cyan)
            addView(providerStatus)
            addView(text("External provider tiles stay disabled until their desktop adapters are configured and exposed through the governed router.", 11, false, muted))
        })
        append(this, panel().apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            addView(column().apply {
                addView(text("ACTIVE CHAT", 11, true, cyan))
                addView(text("Niblit conversation · native desktop model", 11, false, muted))
            }, LinearLayout.LayoutParams(0, -2, 1f))
            addView(button("New chat", true).apply {
                setOnClickListener {
                    history.clear()
                    messages.removeAllViews()
                    prompt.setText("")
                    bubble("assistant", "New conversation. What would you like to work on?")
                }
            })
        })
        append(this, panel().apply {
            addView(text("NATIVE MODEL", 11, true, muted))
            modelSpinner = Spinner(this@MainActivity).apply {
                adapter = ArrayAdapter(this@MainActivity, android.R.layout.simple_spinner_dropdown_item, modelIds)
                background = rounded(inset)
            }
            addView(modelSpinner)
            addView(button("Refresh desktop models", true).apply { setOnClickListener { loadModels() } })
        })
        messages = column()
        append(this, messages, 12)
        bubble("assistant", "Hello. I'm Niblit. Sign in to connect to your desktop's native inference runtime.")
        append(this, panel().apply {
            prompt = field("Message Niblit…").apply { minLines = 2; maxLines = 5; setSingleLine(false) }
            addView(prompt)
            send = button("Send to Niblit")
            addView(send)
            send.setOnClickListener { sendChat() }
        }, 14)
        append(this, text("Responses include the immutable model manifest ID when the desktop runtime provides one. AI analysis cannot authorize a broker trade.", 11, false, muted))
    }
    private fun bubble(role: String, message: String, manifestId: String? = null) {
        val user = role == "user"
        val body = panel().apply {
            background = rounded(if (user) Color.rgb(26, 74, 83) else card)
            addView(text(if (user) "YOU" else "✧ NIBLIT", 11, true, if (user) cyan else violet))
            addView(text(message, 14))
            if (!manifestId.isNullOrBlank()) {
                addView(text("MODEL MANIFEST  ·  " + manifestId, 9, false, muted))
            }
        }
        append(messages, body, 7)
    }
    private fun buildAgents() = page().apply {
        heading(this, "Agent & Capability Hub", "Niblit's connected native subsystems and work surfaces")
        agentsStatus = text("Sign in and run the desktop doctor to load live subsystem status.", 13, true, cyan)
        append(this, panel().apply {
            addView(text("DESKTOP ORCHESTRATION", 11, true, cyan))
            addView(agentsStatus)
            addView(button("Refresh capability map", true).apply { setOnClickListener { refreshDoctor() } })
        })
        val capabilities = listOf(
            "Core & orchestration" to "Runtime manager · event bus · task queue · governed tool execution",
            "GGUF inference team" to "Native llama.cpp Vulkan · model registry · immutable model manifests",
            "Cognition & memory" to "Reasoning · evidence awareness · memory retrieval and lifecycle",
            "Lean Algorithms" to "Market analysis · strategy evaluation · paper trading runtime",
            "Market Desk" to "MT5 demo adapter · market observations · Freqtrade dry-run visibility",
            "Tool integrations" to "Desktop Commander · approved plugins · private device gateway"
        )
        for ((name, detail) in capabilities) {
            append(this, panel().apply {
                addView(text(name, 15, true, white))
                addView(text(detail, 12, false, muted))
            })
        }
        append(this, text("The live doctor reports actual service and process health. Capability labels describe the architecture; they are not proof that every optional integration is currently online.", 11, false, muted))
    }

    private fun buildDoctor() = page().apply {
        heading(this, "Niblit System Doctor", "Dependency graph · process identity · inference readiness · safe repair")
        doctorSummary = text("Sign in to run a full desktop diagnostic.", 14, true, cyan)
        append(this, panel().apply {
            addView(text("SYSTEM HEALTH", 11, true, cyan))
            addView(doctorSummary)
            addView(button("Run full diagnostics", true).apply { setOnClickListener { refreshDoctor() } })
        })
        doctorChecks = column()
        append(this, doctorChecks)
        doctorRepairButton = button("Repair verified Cloud identity", true).apply {
            isEnabled = false
            setOnClickListener { repairDoctor() }
        }
        append(this, doctorRepairButton)
        append(this, text("Repairs are allow-listed and evidence-gated. The current Cloud identity repair does not restart Cloud or unload models. Trading and broker controls are not exposed through the doctor.", 11, false, muted))
    }
    private fun buildMarkets() = page().apply {
        heading(this, "Market Desk", "Authenticated market data and governed proposals; demo dispatch remains locked pending signed P-256 approval")
        append(this, panel().apply {
            surface(this, Color.rgb(16, 56, 65), 21)
            addView(text("◈  MT5 DEMO", 12, true, cyan))
            addView(text("Read verified market state and create non-dispatching proposals. Activation requires Core's signed, single-use P-256 demo approval.", 13, false, muted))
        })
        // Governed multi-venue desk (R24). The phone holds no broker credentials:
        // every call is authenticated by the gateway and authorized by Core.
        heading(this, "Venues", "MT5 demo · Binance Testnet data · Freqtrade dry-run")
        venueStatus = text("Load to read live venue state.", 13, false, muted)
        append(this, panel().apply {
            addView(text("VENUE STATUS", 11, true, cyan))
            addView(venueStatus)
            addView(button("↻ Load venue overview", true).apply { setOnClickListener { refreshVenues() } })
        })
        venuePositions = text("No positions loaded.", 13, false, muted)
        append(this, panel().apply {
            addView(text("OPEN DEMO POSITIONS", 11, true, cyan))
            addView(venuePositions)
        })
        venueTrade = text("No governed proposal. Core revalidates every condition before submission.", 12, false, muted)
        append(this, panel().apply {
            addView(text("GOVERNED DEMO TRADE", 11, true, cyan))
            addView(venueTrade)
        })
        append(this, button("1 · Propose BTCUSDm demo intent").apply {
            setOnClickListener { proposeVenueIntent() }
        })
        append(this, button("2 · P-256 dispatch approval unavailable", true).apply {
            isEnabled = false
            contentDescription = "Demo dispatch is locked until signed P-256 approval is implemented"
        })
        sessionStatus = text("No session status loaded.", 14, true, cyan)
        append(this, panel().apply {
            addView(text("TRADING SESSION", 11, true, muted))
            addView(sessionStatus)
            addView(button("↻ Refresh sessions", true).apply {
                setOnClickListener { refreshSessions() }
            })
        })
        marketSpinner = Spinner(this@MainActivity).apply {
            adapter = ArrayAdapter(this@MainActivity,
                android.R.layout.simple_spinner_dropdown_item, markets)
            background = rounded(inset)
        }
        marketDetails = text("No observations loaded.", 13, false, muted)
        append(this, panel().apply {
            addView(text("MARKET OBSERVATIONS", 11, true, cyan))
            addView(marketSpinner)
            addView(marketDetails)
            addView(button("↻ Load markets", true).apply { setOnClickListener { refreshMarkets() } })
        })
        heading(this, "Demo proposal parameters", "These are local review inputs only; broker execution stays locked pending signed Core approval.")
        val controls = panel()
        fun numeric(label: String, initial: String): EditText {
            controls.addView(text(label, 12, true, muted))
            val input = field(label, initial, true)
            append(controls, input, 2)
            return input
        }
        controls.addView(text("Broker symbol", 12, true, muted))
        symbol = field("ETHUSDm", "ETHUSDm")
        append(controls, symbol, 2)
        volume = numeric("Volume (lots)", "0.10")
        minutes = numeric("Session time (minutes)", "60")
        entries = numeric("Maximum entries", "3")
        positions = numeric("Maximum simultaneous positions", "1")
        riskPercent = numeric("Maximum risk per trade (%)", "0.25")
        riskCash = numeric("Maximum cash risk (account currency)", "25")
        append(this, controls)
        tradeStatus = text("Not reviewed. No session changes sent.", 13, false, muted)
        append(this, panel().apply {
            addView(text("MARKET READINESS", 11, true, cyan))
            addView(tradeStatus)
        })
        append(this, button("1 · Review with Niblit + MT5").apply {
            setOnClickListener { tradeAction("readiness") }
        })
        append(this, button("2 · Run recorded market observation", true).apply {
            setOnClickListener { tradeAction("propose") }
        })
        append(this, button("3 · Activate DEMO session · locked").apply {
            isEnabled = false
            contentDescription = "Activation requires signed single-use P-256 demo-dispatch approval"
        })
        append(this, button("Stop selected session", true).apply {
            setOnClickListener { tradeAction("stop") }
        })
        heading(this, "Exit Cognition", "Evidence-based advice; broker action remains separately authorized.")
        advisoryText = text("Select an observed instrument and request an AI explanation.", 13, false, muted)
        append(this, panel().apply {
            addView(advisoryText)
            addView(button("✦ Explain with AI", true).apply {
                setOnClickListener { explainMarket() }
            })
        })
    }

    private fun buildAccount() = page().apply {
        heading(this, "Settings & Client Portal", "Appearance · private desktop connection · account")
        append(this, panel().apply {
            addView(text("NATIVE APPEARANCE", 11, true, cyan))
            val glass = Switch(this@MainActivity).apply {
                text = "Translucent glass surfaces"
                setTextColor(white)
                isChecked = glassMode
                setOnCheckedChangeListener { _, checked ->
                    glassMode = checked
                    getSharedPreferences("niblit-ui", MODE_PRIVATE).edit().putBoolean("glass_mode", checked).apply()
                    rootFrame?.let { applyGlassMode(it) }
                }
            }
            addView(glass)
            addView(text("Ambient colour layers remain behind the panels. Disable this to use fully opaque surfaces.", 11, false, muted))
            val transparencyLabel = text("Panel transparency: $uiTransparency%", 12, true, cyan)
            addView(transparencyLabel)
            addView(SeekBar(this@MainActivity).apply {
                max = 90
                progress = uiTransparency
                contentDescription = "Interface transparency, zero is opaque and ninety is highly transparent"
                setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
                    override fun onProgressChanged(seekBar: SeekBar?, progress: Int, fromUser: Boolean) {
                        uiTransparency = progress.coerceIn(0, 90)
                        transparencyLabel.text = "Panel transparency: $uiTransparency%"
                        if (fromUser) {
                            getSharedPreferences("niblit-ui", MODE_PRIVATE).edit()
                                .putInt("ui_transparency", uiTransparency).apply()
                            rootFrame?.let { applyGlassMode(it) }
                        }
                    }
                    override fun onStartTrackingTouch(seekBar: SeekBar?) = Unit
                    override fun onStopTrackingTouch(seekBar: SeekBar?) = Unit
                })
            })
            addView(text("0% is opaque; 90% is highly transparent. The Niblit ambient mark remains behind the interface.", 11, false, muted))
            addView(text("Logo state: cyan idle · faster pulse while working · green success · red failure.", 11, false, muted))
        })
        accountStatus = text("Not signed in", 15, true, cyan)
        append(this, panel().apply {
            addView(text("ACCOUNT STATUS", 11, true, muted))
            addView(accountStatus)
            addView(text("Approved users can chat and view market observations. Only administrators can activate bounded demo trading.", 12, false, muted))
        })
        append(this, text("PRIVATE HTTPS GATEWAY", 12, true, cyan), 14)
        hostInput = field("https://your-private-niblit-gateway").apply { setText(DESKTOP_UI_HOST) }
        append(this, hostInput)
        append(this, text("The Windows desktop runs Core, Cloud and the mobile gateway. Connect through your private Tailscale HTTPS address, not localhost or a public broker port.", 12, false, muted))
        usernameInput = field("Username")
        passwordInput = field("Password").apply { inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD }
        confirmInput = field("Confirm password (sign-up only)").apply { inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD }
        append(this, usernameInput)
        append(this, passwordInput)
        append(this, confirmInput)
        workspaceAck = CheckBox(this@MainActivity).apply {
            text = "I understand approved members can see shared-workspace conversations."
            setTextColor(muted)
        }
        append(this, workspaceAck)
        append(this, button("Log in").apply { setOnClickListener { authenticate(false) } })
        append(this, button("Sign up · Request administrator approval", true).apply { setOnClickListener { authenticate(true) } })
        append(this, button("Log out", true).apply { setOnClickListener { signOut() } })
        append(this, text("Account approval is issued by your existing Client Portal. This app never stores broker credentials.", 12, false, muted))
        append(this, text("Niblit Android 0.5.5 · authenticated Market Desk gateway", 10, false, muted))
    }
    private fun base(): String {
        val raw = hostInput.text.toString().trim().trimEnd('/')
        val uri = URI(raw)
        require(uri.scheme == "https" && !uri.host.isNullOrBlank()
            && uri.host != "127.0.0.1" && uri.host != "localhost"
            && uri.rawUserInfo == null && uri.path.isNullOrEmpty()
            && uri.query == null && uri.fragment == null) {
            "Enter the private Niblit HTTPS gateway without any path."
        }
        return raw
    }

    private class GatewayHttpException(val statusCode: Int, detail: String) :
        java.io.IOException("Niblit gateway HTTP $statusCode: $detail")

    private fun restoreRememberedSession() {
        val saved = rememberedSession.load() ?: return
        hostInput.setText(saved.host)
        task("Verifying encrypted remembered session…") {
            try {
                val profile = request(saved.host, saved.token, "/mobile/me")
                runOnUiThread {
                    if (token != null) return@runOnUiThread
                    token = saved.token
                    operatorName = profile.optString("name", "mobile-operator")
                    isAdmin = profile.optString("role", "viewer").lowercase() in
                        listOf("owner", "admin", "administrator", "superadmin")
                    accountStatus.text = "Signed in: $operatorName\nRole: " + profile.optString("role", "viewer")
                    banner.text = "Connected · remembered Client Portal session"
                    showTab(TAB_CHAT)
                    refreshHome()
                    loadModels()
                    refreshDoctor()
                }
            } catch (exc: GatewayHttpException) {
                if (exc.statusCode == 401) rememberedSession.clear()
                throw exc
            }
        }
    }

    private fun request(host: String, access: String?, path: String, body: JSONObject? = null): JSONObject {
        val connection = (URL(host + path).openConnection() as HttpsURLConnection).apply {
            connectTimeout = 12000
            readTimeout = when {
                path.endsWith("/chat") -> 240000
                path.contains("/doctor") || path.contains("/repair") -> 60000
                else -> 25000
            }
            instanceFollowRedirects = false
            setRequestProperty("Accept", "application/json; charset=utf-8")
            if (!access.isNullOrEmpty()) setRequestProperty("Authorization", "Bearer " + access)
            if (body != null) {
                requestMethod = "POST"
                doOutput = true
                setRequestProperty("Content-Type", "application/json; charset=utf-8")
                outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }
            }
        }
        return try {
            val code = connection.responseCode
            val stream = if (code in 200..299) connection.inputStream else connection.errorStream
            val bytes = stream?.use { it.readBytes() } ?: ByteArray(0)
            val responseText = String(bytes, Charsets.UTF_8)
            if (code !in 200..299) {
                val detail = runCatching { JSONObject(responseText).optString("detail") }
                    .getOrDefault("")
                    .ifBlank { connection.responseMessage ?: "Request was refused" }
                throw GatewayHttpException(code, detail)
            }
            if (responseText.isBlank()) JSONObject() else JSONObject(responseText)
        } finally {
            connection.disconnect()
        }
    }

    private fun task(message: String, action: () -> Unit) {
        activeOperations += 1
        runOnUiThread {
            setActivityState("busy")
            banner.text = "◌  " + message
        }
        work.execute {
            try {
                action()
                runOnUiThread {
                    activeOperations = (activeOperations - 1).coerceAtLeast(0)
                    setActivityState(if (activeOperations > 0) "busy" else "success")
                }
            } catch (exc: Exception) {
                runOnUiThread {
                    activeOperations = (activeOperations - 1).coerceAtLeast(0)
                    setActivityState("failure")
                    val http = exc as? GatewayHttpException
                    if (http?.statusCode == 401 && token != null) {
                        token = null
                        isAdmin = false
                        sessionId = null
                        proposalId = null
                        proposalHash = null
                        rememberedSession.clear()
                        if (::accountStatus.isInitialized) accountStatus.text = "Session expired - sign in again"
                        showTab(TAB_SETTINGS)
                    }
                    banner.text = when (http?.statusCode) {
                        401 -> "Session expired or not authenticated. Sign in again."
                        403 -> "Access denied (403): ${http.message}. Session retained; check gateway policy and account role."
                        503 -> "Gateway reached, but Core, Cloud or Client Portal is unavailable (503). Session retained."
                        else -> "Request failed: " + (exc.message ?: "Private gateway unavailable")
                    }
                    Toast.makeText(this, banner.text, Toast.LENGTH_LONG).show()
                }
            }
        }
    }
    private fun authenticate(signup: Boolean) {
        val host = try { base() } catch (exc: Exception) { banner.text = exc.message; return }
        val user = usernameInput.text.toString().trim()
        val password = passwordInput.text.toString()
        if (user.length !in 3..80 || password.length < 12) {
            banner.text = "Username 3–80 characters; password 12 characters minimum."
            return
        }
        if (signup && (confirmInput.text.toString() != password || !workspaceAck.isChecked)) {
            banner.text = "Confirm your password and acknowledge workspace visibility."
            return
        }
        val body = JSONObject().put("username", user).put("password", password)
        if (signup) body.put("shared_workspace_acknowledged", true)
        task(if (signup) "Requesting admin approval…" else "Signing in…") {
            val response = request(host, null,
                if (signup) "/mobile/signup" else "/mobile/login", body)
            val newToken = if (signup) null else response.getString("session_token")
            val profile = if (newToken == null) null else request(host, newToken, "/mobile/me")
            if (newToken != null) {
                rememberedSession.save(host, newToken, response.optLong("expires_in", 28800L))
            }
            runOnUiThread {
                passwordInput.setText("")
                confirmInput.setText("")
                if (signup) {
                    banner.text = "● Approval requested · Administrator review required"
                } else {
                    token = newToken
                    operatorName = user
                    isAdmin = (profile?.optString("role","viewer") ?: "viewer").lowercase() in
                        listOf("owner","admin","administrator","superadmin")
                    accountStatus.text = "● Signed in: " + user +
                        "\nRole: " + profile?.optString("role","viewer") +
                        "\nAccount ID: " + profile?.optString("account_id","unavailable")
                    banner.text = "● Connected · Client Portal"
                    history.clear()
                    messages.removeAllViews()
                    bubble("assistant", "Welcome back, $user. Your desktop AI is available through this private connection.")
                    showTab(TAB_CHAT)
                    refreshHome()
                    loadModels()
                    refreshDoctor()
                }
            }
        }
    }

    private fun signOut() {
        val access = token ?: return
        val host = try { base() } catch (exc: Exception) { banner.text = exc.message; return }
        token = null; isAdmin = false; sessionId = null
        rememberedSession.clear()
        proposalId = null; proposalHash = null
        history.clear()
        accountStatus.text = "● Signed out"
        homeStatus.text = "Sign in to see your desktop's live status."
        messages.removeAllViews()
        bubble("assistant", "Signed out. Sign in to access Niblit.")
        showTab(TAB_SETTINGS)
        task("Signing out…") {
            try { request(host, access, "/mobile/logout", JSONObject()) }
            finally { runOnUiThread { banner.text = "● Signed out" } }
        }
    }

    private fun refreshHome() {
        val access = token ?: run { homeStatus.text = "Sign in to connect."; return }
        val host = try { base() } catch (exc: Exception) { banner.text = exc.message; return }
        task("Checking Niblit services…") {
            val system = request(host, access, "/mobile/system")
            val overview = request(host, access, "/market/overview")
            val session = overview.optJSONObject("session")
            val sessions = JSONObject().put("sessions", JSONArray())
            if (session != null && session.optString("session_id").isNotBlank()) {
                sessions.getJSONArray("sessions").put(JSONObject()
                    .put("id", session.optString("session_id"))
                    .put("state", session.optString("status"))
                    .put("symbol", session.optString("symbol")))
            }
            runOnUiThread {
                if (token != access) return@runOnUiThread
                isAdmin = system.optBoolean("demo_controls_available")
                homeStatus.text = if (system.optBoolean("core_online")) {
                    "Desktop Core: connected" + "\nCloud inference: " + system.optString("cloud_health", "unknown") +
                        "\nProfile: " + system.optString("runtime", "native") +
                        "\nRole: " + system.optString("role", "viewer")
                } else "Gateway connected - Desktop Core unavailable"
                updateSessions(sessions)
                banner.text = "OK - Private desktop gateway connected"
            }
        }
    }

    private fun updateSessions(data: JSONObject) {
        val arr = data.optJSONArray("sessions") ?: JSONArray()
        val active = mutableListOf<String>()
        sessionId = null
        for (i in 0 until arr.length()) {
            val row = arr.optJSONObject(i) ?: continue
            if (row.optString("state") == "active") {
                sessionId = row.optString("id")
                active.add(row.optString("symbol") + " · Active")
            }
        }
        sessionStatus.text = if (active.isEmpty()) "No active demo sessions" else active.joinToString("\n")
    }

    private fun refreshDoctor() {
        val access = token ?: run { doctorSummary.text = "Sign in to run diagnostics."; showTab(TAB_SETTINGS); return }
        val host = try { base() } catch (exc: Exception) { banner.text = exc.message; return }
        task("Running Niblit system diagnostics") {
            val data = request(host, access, "/mobile/doctor")
            runOnUiThread {
                if (token != access) return@runOnUiThread
                val status = data.optString("status", "unknown")
                val inference = data.optJSONObject("inference") ?: JSONObject()
                val models = inference.optJSONArray("models") ?: JSONArray()
                val loaded = (0 until models.length()).count { models.optJSONObject(it)?.optBoolean("loaded") == true }
                doctorSummary.text = "Overall: " + status.uppercase() +
                    "\nCloud inference: " + inference.optString("status", "unknown") +
                    "\nLoaded native models: " + loaded +
                    "\nSupervisor config: " + data.optString("config_revision", "unknown")
                doctorChecks.removeAllViews()
                val deps = data.optJSONArray("dependencies") ?: JSONArray()
                for (i in 0 until deps.length()) {
                    val item = deps.optJSONObject(i) ?: continue
                    val state = item.optString("state", "unknown")
                    val colour = if (state == "ready") Color.rgb(78, 224, 142) else if (state == "failed" || state == "blocked") Color.rgb(255, 95, 105) else muted
                    append(doctorChecks, text(state.uppercase() + " | " + item.optString("dependency") + " | HTTP " + item.optString("http", "n/a"), 12, true, colour), 4)
                }
                val managed = data.optJSONArray("managed_services") ?: JSONArray()
                for (i in 0 until managed.length()) {
                    val item = managed.optJSONObject(i) ?: continue
                    val ok = item.optBoolean("identity_ok")
                    val health = item.optBoolean("health")
                    val colour = if (ok && health) Color.rgb(78, 224, 142) else if (item.optBoolean("required")) Color.rgb(255, 95, 105) else muted
                    append(doctorChecks, text((if (ok) "IDENTITY OK" else "IDENTITY " + item.optString("identity_reason")) + " | " + item.optString("service") + " | PID " + item.optString("listener_pid", "n/a"), 11, false, colour), 3)
                }
                val repairs = data.optJSONArray("safe_repairs") ?: JSONArray()
                val canRepair = isAdmin && (0 until repairs.length()).any { repairs.optString(it) == "reconcile-cloud-identity" }
                doctorRepairButton.isEnabled = canRepair
                val coreRuntime = data.optJSONObject("core_runtime") ?: JSONObject()
                agentsStatus.text = "Doctor: " + status.uppercase() + " | Core runtime: " +
                    coreRuntime.optString("runtime_state", "available") + " | Loaded GGUF models: " + loaded
                banner.text = if (status == "ready") "OK - Niblit doctor: all required services ready" else "! - Niblit doctor found issues to review"
            }
        }
    }

    private fun repairDoctor() {
        val access = token ?: return
        if (!isAdmin) { banner.text = "Administrator access required"; return }
        val host = try { base() } catch (exc: Exception) { banner.text = exc.message; return }
        AlertDialog.Builder(this)
            .setTitle("Reconcile Cloud process identity?")
            .setMessage("The desktop supervisor will verify the exact live Cloud process, interpreter, command line, listener and health endpoint, then repair only its PID/identity records. Cloud will not restart and loaded models will remain in memory.")
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Repair verified identity") { _, _ ->
                task("Reconciling verified Cloud identity…") {
                    request(host, access, "/mobile/doctor/repair", JSONObject().put("action", "reconcile-cloud-identity"))
                    runOnUiThread { banner.text = "OK - Cloud identity reconciled without restart"; refreshDoctor() }
                }
            }.show()
    }
    private fun refreshSessions() {
        val access = token ?: run { showTab(TAB_SETTINGS); return }
        val host = try { base() } catch (exc: Exception) { banner.text = exc.message; return }
        task("Refreshing Core Market Desk session…") {
            val overview = request(host, access, "/market/overview")
            val session = overview.optJSONObject("session")
            val mapped = JSONObject().put("sessions", JSONArray())
            if (session != null && session.optString("session_id").isNotBlank()) {
                mapped.getJSONArray("sessions").put(JSONObject()
                    .put("id", session.optString("session_id"))
                    .put("state", session.optString("status"))
                    .put("symbol", session.optString("symbol")))
            }
            runOnUiThread {
                if (token != access) return@runOnUiThread
                updateSessions(mapped)
                if (session == null) {
                    sessionStatus.text = "No active Core session. Demo activation remains locked pending signed P-256 approval."
                }
                banner.text = "● Market Desk session state refreshed"
            }
        }
    }

    private fun loadModels() {
        val access = token ?: return
        val host = try { base() } catch (exc: Exception) { banner.text = exc.message; return }
        task("Discovering loaded desktop GGUF models…") {
            val data = request(host, access, "/mobile/models")
            val arr = data.optJSONArray("data") ?: JSONArray()
            val found = mutableListOf<String>()
            for (i in 0 until arr.length()) {
                val item = arr.optJSONObject(i) ?: continue
                if (item.optBoolean("loaded")) item.optString("id").takeIf { it.isNotBlank() }?.let { found.add(it) }
            }
            val providers = data.optJSONObject("providers") ?: JSONObject()
            runOnUiThread {
                if (token != access) return@runOnUiThread
                modelIds.clear(); modelIds.addAll(found)
                (modelSpinner.adapter as ArrayAdapter<*>).notifyDataSetChanged()
                providerStatus.text = "Niblit Native | " + found.size + " loaded GGUF model(s) | desktop Vulkan"
                providerButtons["Niblit"]?.isEnabled = found.isNotEmpty()
                providerButtons["OpenAI"]?.isEnabled = false
                providerButtons["Gemini"]?.isEnabled = false
                providerButtons["Claude"]?.isEnabled = false
                banner.text = if (found.isNotEmpty()) "OK - Desktop models connected" else "! - No native model currently loaded"
            }
        }
    }
    private fun sendChat() {
        val access = token ?: run { showTab(TAB_SETTINGS); banner.text = "Sign in first"; return }
        if (busy) return
        val host = try { base() } catch (exc: Exception) { banner.text = exc.message; return }
        val message = prompt.text.toString().trim()
        val model = modelSpinner.selectedItem?.toString() ?: return
        if (message.isBlank() || message.length > 6000) return
        val turns = JSONArray()
        for ((role, content) in history.takeLast(10)) {
            turns.put(JSONObject().put("role",role).put("content",content))
        }
        turns.put(JSONObject().put("role","user").put("content",message))
        val payload = JSONObject().put("model",model).put("messages",turns).put("max_tokens",512)
        busy = true
        send.isEnabled = false
        prompt.setText("")
        bubble("user",message)
        task("Niblit is thinking…") {
            try {
                val result = request(host,access,"/mobile/chat",payload)
                val reply = result.optJSONArray("choices")?.optJSONObject(0)
                    ?.optJSONObject("message")?.optString("content").orEmpty().ifBlank { "(No response)" }
                val manifestId = result.optJSONObject("niblit_model")?.optString("manifest_id")?.takeIf { !it.isNullOrBlank() }
                runOnUiThread {
                    if (token != access) return@runOnUiThread
                    history.add("user" to message)
                    history.add("assistant" to reply)
                    while (history.size > 24) history.removeAt(0)
                    lastManifestId = manifestId
                    bubble("assistant", reply, manifestId)
                    banner.text = "OK - Answer from " + model
                }
            } finally { runOnUiThread { busy = false; send.isEnabled = true } }
        }
    }

    private fun refreshMarkets() {
        val access = token ?: run { showTab(TAB_SETTINGS); return }
        val host = try { base() } catch (exc: Exception) { banner.text = exc.message; return }
        task("Refreshing Core Market Desk…") {
            val overview = request(host, access, "/market/overview")
            val catalog = request(host, access, "/market/strategies")
            val arr = catalog.optJSONArray("strategies") ?: JSONArray()
            val found = mutableListOf<String>()
            for (i in 0 until arr.length()) {
                val row = arr.optJSONObject(i) ?: continue
                found.add(row.optString("strategy_id", row.optString("id", "strategy")) +
                    " · " + row.optString("status", "unknown"))
            }
            val account = overview.optJSONObject("account") ?: JSONObject()
            val policy = overview.optJSONObject("policy") ?: JSONObject()
            runOnUiThread {
                if (token != access) return@runOnUiThread
                markets.clear(); markets.addAll(found)
                (marketSpinner.adapter as ArrayAdapter<*>).notifyDataSetChanged()
                marketDetails.text = found.size.toString() + " Core strategies" +
                    "\nMarket data: " + overview.optString("data_status", "unknown") +
                    "\nAccount: " + (if (account.optBoolean("connected")) "verified" else account.optString("error", "unavailable")) +
                    "\nExecution policy: " + policy.optString("execution_mode", "unknown") +
                    " · demo only: " + policy.optBoolean("demo_only", false)
                banner.text = "● Authenticated Core Market Desk refreshed"
            }
        }
    }

    private fun refreshVenues() {
        val access = token ?: run { showTab(TAB_SETTINGS); return }
        val host = try { base() } catch (exc: Exception) { banner.text = exc.message; return }
        task("Reading authenticated Core Market Desk…") {
            val overview = request(host, access, "/market/overview")
            val account = request(host, access, "/market/account")
            val positions = request(host, access, "/market/positions")
            runOnUiThread {
                if (token != access) return@runOnUiThread
                val accountState = overview.optJSONObject("account") ?: JSONObject()
                val mt5 = account.optJSONObject("mt5") ?: JSONObject()
                val exposure = overview.optJSONObject("exposure") ?: JSONObject()
                val policy = overview.optJSONObject("policy") ?: JSONObject()
                venueStatus.text = buildString {
                    append("Core Market API: connected")
                    append("\nPortal role: ").append(account.optJSONObject("operator")?.optString("role", "owner") ?: "authenticated")
                    append("\nBroker account: ").append(if (accountState.optBoolean("connected")) "verified" else "NOT BOUND")
                    append("\nAccount mode: ").append(accountState.optString("mode", "unknown"))
                    if (!accountState.optString("error").isNullOrBlank()) {
                        append("\nBinding: ").append(accountState.optString("error"))
                    }
                    append("\nMT5 telemetry: ").append(if (mt5.optBoolean("connected")) "connected" else mt5.optString("error", "unavailable"))
                    append("\nPolicy: ").append(policy.optString("execution_mode", "observe"))
                    append(" · demo only: ").append(policy.optBoolean("demo_only", true))
                    append("\nOpen positions (Core-owned): ").append(exposure.optInt("open_positions", 0))
                    append(" · broker projection: ").append(if (exposure.optBoolean("available")) "available" else "unavailable")
                    append("\nDispatch: disabled by default · paper backend")
                }
                val rows = positions.optJSONArray("positions") ?: JSONArray()
                venuePositions.text = if (rows.length() == 0) "No Core-owned open positions. Broker position enumeration remains separately gated." else
                    (0 until rows.length()).joinToString("\n") { i ->
                        val p = rows.optJSONObject(i) ?: return@joinToString ""
                        "• " + p.optString("symbol") + " " + p.optString("side") +
                            " " + p.optDouble("volume", 0.0) + " @ " + p.optDouble("entry_price", 0.0) +
                            "\n   State " + p.optString("state", "unknown") +
                            " · SL " + p.optDouble("stop_loss", 0.0) + " · TP " + p.optDouble("take_profit", 0.0)
                    }
                banner.text = "● Market Desk data loaded through authenticated gateway"
            }
        }
    }

    private fun proposeVenueIntent() {
        val access = token ?: run { showTab(TAB_SETTINGS); return }
        if (!isAdmin) { banner.text = "Administrator approval required for demo controls"; return }
        val host = try { base() } catch (exc: Exception) { banner.text = exc.message; return }
        val body = JSONObject()
            .put("symbol", "BTCUSDm").put("side", "buy").put("volume", 0.01)
            .put("stop_distance", 250.0).put("take_profit_distance", 500.0)
            .put("max_spread_points", 2000).put("requested_by", operatorName)
            .put("note", "mobile governed demo proposal")
        task("Core is building the proposal…") {
            val result = request(host, access, "/mobile/venues/mt5/intents", body)
            val plan = result.optJSONObject("plan") ?: JSONObject()
            runOnUiThread {
                if (token != access) return@runOnUiThread
                venueIntentId = result.optString("intent_id")
                venueIntentHash = plan.optString("plan_hash")
                venueTrade.text = "Proposal " + venueIntentId +
                    "\nState: " + result.optString("state") +
                    "\nEntry ref: " + plan.optDouble("entry_reference", 0.0) +
                    "\nSL: " + plan.optDouble("sl", 0.0) + "  TP: " + plan.optDouble("tp", 0.0) +
                    "\nRisk: " + plan.optDouble("risk_usd", 0.0) + " " +
                    (plan.optJSONObject("account")?.optString("currency") ?: "") +
                    "  R:R " + plan.optDouble("reward_risk", 0.0) +
                    "\nNo order submitted. Dispatch remains locked pending signed P-256 approval."
                banner.text = "● Proposal ready for review"
            }
        }
    }

    private fun approveAndExecuteVenue() {
        banner.text = "Demo dispatch is locked: signed, single-use P-256 Core approval is not yet implemented."
        venueTrade.text = "Proposal remains non-dispatching. No broker request was sent."
    }

    private fun explainMarket() {
        advisoryText.text = "Use Niblit AI Chat for analysis of verified Market Desk observations. " +
            "Mobile advisory controls must not submit, modify or close broker orders."
        showTab(TAB_CHAT)
    }

    private fun tradeAction(action: String) {
        if (action == "activate") {
            banner.text = "Demo activation is locked pending signed, single-use P-256 Core approval."
            return
        }
        val access = token ?: run { banner.text = "Sign in first"; showTab(TAB_SETTINGS); return }
        if (!isAdmin) { banner.text = "Administrator authorization required"; return }
        val host = try { base() } catch (exc: Exception) { banner.text = exc.message; return }
        when (action) {
            "readiness" -> task("Checking authenticated demo readiness…") {
                val account = request(host, access, "/market/account")
                val policy = request(host, access, "/market/policy")
                val controls = account.optJSONObject("controls") ?: JSONObject()
                val mt5 = account.optJSONObject("mt5") ?: JSONObject()
                runOnUiThread {
                    if (token != access) return@runOnUiThread
                    tradeStatus.text = "Broker account: " + (if (account.optBoolean("connected")) "verified" else "not bound") +
                        "\nMode: " + account.optString("mode", "unknown") +
                        "\nMT5 telemetry: " + (if (mt5.optBoolean("connected")) "connected" else mt5.optString("error", "unavailable")) +
                        "\nDelivery: " + controls.optString("delivery_blocker", "not verified") +
                        "\nPolicy: " + policy.optString("execution_mode", "observe") +
                        "\nDispatch: paper by default; not authorized"
                    banner.text = "● Core readiness checked; dispatch remains locked"
                }
            }
            "propose" -> task("Running recorded market observation…") {
                val selected = symbol.text.toString().trim().ifBlank { "BTCUSDm" }
                val body = JSONObject()
                    .put("source", "recorded")
                    .put("symbols", JSONArray().put(selected))
                    .put("timeframe", "15m")
                    .put("bars", 300)
                val result = request(host, access, "/market/observe", body)
                val evaluations = result.optJSONArray("evaluations") ?: JSONArray()
                val opportunities = result.optJSONArray("opportunities") ?: JSONArray()
                val errors = result.optJSONArray("errors") ?: JSONArray()
                runOnUiThread {
                    if (token != access) return@runOnUiThread
                    tradeStatus.text = "Observation: " + selected +
                        "\nEvaluations: " + evaluations.length() +
                        " · signals: " + opportunities.length() +
                        " · data errors: " + errors.length() +
                        "\nNo order or session activation was requested."
                    banner.text = "● Market observation completed without dispatch"
                }
            }
            "stop" -> task("Stopping Core observation workers…") {
                val result = request(host, access, "/market/session/stop", JSONObject())
                runOnUiThread {
                    if (token != access) return@runOnUiThread
                    sessionId = null
                    sessionStatus.text = "Observation workers stopped. Open broker positions are untouched."
                    tradeStatus.text = result.optString("detail", "Observation workers stopped.")
                    banner.text = "● Core observers stopped; no broker position was closed"
                }
            }
            else -> banner.text = "Unsupported Market Desk action"
        }
    }

}



private class AmbientBackdropView(context: Context) : View(context) {
    private val glow = Paint(Paint.ANTI_ALIAS_FLAG)

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        canvas.drawColor(Color.rgb(7, 12, 25))
        drawGlow(canvas, width * 0.12f, height * 0.10f, width * 0.78f, Color.rgb(20, 185, 178), 72)
        drawGlow(canvas, width * 0.92f, height * 0.40f, width * 0.66f, Color.rgb(112, 83, 220), 62)
        drawGlow(canvas, width * 0.36f, height * 1.02f, width * 0.86f, Color.rgb(35, 105, 210), 48)
    }

    private fun drawGlow(canvas: Canvas, x: Float, y: Float, radius: Float, color: Int, alpha: Int) {
        glow.shader = RadialGradient(
            x, y, radius,
            intArrayOf(Color.argb(alpha, Color.red(color), Color.green(color), Color.blue(color)), Color.TRANSPARENT),
            null, Shader.TileMode.CLAMP
        )
        canvas.drawCircle(x, y, radius, glow)
        glow.shader = null
    }
}
