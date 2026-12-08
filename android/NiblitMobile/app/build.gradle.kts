plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}
android {
    namespace = "ai.niblit.mobile"
    compileSdk = 35
    defaultConfig {
        applicationId = "ai.niblit.mobile"
        minSdk = 26
        targetSdk = 35
        versionCode = 8
        versionName = "0.5.1"
        // Gateway origin is deployment configuration, never source. Unset
        // builds get an empty host and the client refuses to call it.
        val gatewayHost = System.getenv("NIBLIT_UI_GATEWAY_HOST")
            ?: (project.findProperty("niblitUiGatewayHost") as String?) ?: ""
        val gatewayPort = System.getenv("NIBLIT_UI_GATEWAY_PORT")?.toIntOrNull() ?: 8443
        buildConfigField("String", "GATEWAY_HOST", "\"$gatewayHost\"")
        buildConfigField("int", "GATEWAY_PORT", gatewayPort.toString())
    }
    compileOptions { sourceCompatibility = JavaVersion.VERSION_17; targetCompatibility = JavaVersion.VERSION_17 }
    kotlinOptions { jvmTarget = "17" }
    buildFeatures { buildConfig = true }
}
