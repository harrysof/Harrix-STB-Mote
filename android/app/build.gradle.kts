plugins {
    id("com.android.application")
}

android {
    namespace = "com.harris.stbremote"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.harris.stbremote"
        minSdk = 23
        targetSdk = 36
        versionCode = 1
        versionName = "1.0"
    }

    buildTypes {
        debug {
            isMinifyEnabled = false
        }
        release {
            isMinifyEnabled = false
            // Sideload build: sign with the local Android debug key.
            signingConfig = signingConfigs.getByName("debug")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}
