// The fitter behind the official-timetable watchdog. It calculates with the very same Adhan
// library and version the app uses (adhan2 0.0.6), so the parameters it writes reproduce the
// official times on phones exactly as they do here.
plugins {
    kotlin("jvm") version "2.2.20"
    application
}

repositories { mavenCentral() }

dependencies {
    implementation("com.batoulapps.adhan:adhan2-jvm:0.0.6")
    implementation("org.json:json:20250517")
}

// No toolchain pinned: it builds with whichever JDK 17+ runs Gradle, so a change in the runner's
// preinstalled JDKs can never stop the watchdog.
kotlin { compilerOptions { jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17) } }
java { sourceCompatibility = JavaVersion.VERSION_17; targetCompatibility = JavaVersion.VERSION_17 }

application { mainClass.set("FitKt") }
