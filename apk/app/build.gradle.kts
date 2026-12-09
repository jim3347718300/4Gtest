plugins {
    id("com.android.application")
}

android {
    namespace = "com.g4test.cellprobe"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.g4test.cellprobe"
        minSdk = 26
        targetSdk = 34
        versionCode = 4
        versionName = "1.4.0"
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    buildFeatures {
        buildConfig = false
    }
}

// 故意不引入任何依赖：只用 Android Framework API，构建离线也能过
