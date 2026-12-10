plugins { id("com.android.application"); id("org.jetbrains.kotlin.android"); id("org.jetbrains.kotlin.kapt") }
android {
    namespace = "ru.gistrueapi.warehouse"
    compileSdk = 35
    defaultConfig {
        applicationId = "ru.gistrueapi.warehouse"
        minSdk = 26
        targetSdk = 35
        versionCode = 4
        versionName = "0.3.1"
        buildConfigField("String", "OFFICE_HTTP_ORIGIN", "\"\"")
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }
    signingConfigs {
        create("testPilot") {
            val path = System.getenv("WAREHOUSE_TEST_KEYSTORE")
            if (path != null) {
                storeFile = file(path); storePassword = System.getenv("WAREHOUSE_TEST_STORE_PASSWORD")
                keyAlias = System.getenv("WAREHOUSE_TEST_KEY_ALIAS") ?: "warehouse-test"
                keyPassword = System.getenv("WAREHOUSE_TEST_KEY_PASSWORD")
            }
        }
        create("officeRelease") {
            val path = System.getenv("WAREHOUSE_OFFICE_KEYSTORE")
            if (path != null) {
                storeFile = file(path); storePassword = System.getenv("WAREHOUSE_OFFICE_STORE_PASSWORD")
                keyAlias = System.getenv("WAREHOUSE_OFFICE_KEY_ALIAS")
                keyPassword = System.getenv("WAREHOUSE_OFFICE_KEY_PASSWORD")
            }
        }
    }
    flavorDimensions += "environment"
    productFlavors {
        create("homeTest") {
            dimension = "environment"; applicationIdSuffix = ".test"
            resValue("string", "app_name", "Склад · ТЕСТ")
            buildConfigField("boolean", "HOME_TEST", "true")
            manifestPlaceholders["cleartext"] = "true"
        }
        create("office") {
            dimension = "environment"
            resValue("string", "app_name", "Склад")
            buildConfigField("boolean", "HOME_TEST", "false")
            manifestPlaceholders["cleartext"] = "false"
        }
        create("officeLan") {
            dimension = "environment"
            resValue("string", "app_name", "Склад")
            buildConfigField("boolean", "HOME_TEST", "false")
            val origin = providers.gradleProperty("warehouseOfficeHttpOrigin").orElse("").get()
            buildConfigField("String", "OFFICE_HTTP_ORIGIN", "\""+origin.replace("\\", "\\\\").replace("\"", "\\\"")+"\"")
            manifestPlaceholders["cleartext"] = "true"
        }
    }
    buildTypes {
        getByName("debug") { applicationIdSuffix = ".dev" }
        getByName("release") { isMinifyEnabled = false }
    }
    if (System.getenv("WAREHOUSE_TEST_KEYSTORE") != null)
        productFlavors.getByName("homeTest").signingConfig = signingConfigs.getByName("testPilot")
    if (System.getenv("WAREHOUSE_OFFICE_KEYSTORE") != null) {
        productFlavors.getByName("office").signingConfig = signingConfigs.getByName("officeRelease")
        productFlavors.getByName("officeLan").signingConfig = signingConfigs.getByName("officeRelease")
    }
    buildFeatures { buildConfig = true }
    compileOptions { sourceCompatibility = JavaVersion.VERSION_17; targetCompatibility = JavaVersion.VERSION_17 }
    kotlinOptions { jvmTarget = "17" }
    lint { abortOnError = true }
}
dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.webkit:webkit:1.12.1")
    implementation("androidx.room:room-runtime:2.7.1")
    kapt("androidx.room:room-compiler:2.7.1")
    testImplementation("junit:junit:4.13.2")
    androidTestImplementation("androidx.test:runner:1.6.2")
    androidTestImplementation("androidx.test.ext:junit:1.2.1")
    androidTestImplementation("androidx.room:room-testing:2.7.1")
}
