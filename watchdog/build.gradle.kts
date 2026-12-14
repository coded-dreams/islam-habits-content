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

kotlin { jvmToolchain(21) }

application { mainClass.set("FitKt") }
