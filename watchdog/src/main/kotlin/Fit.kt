// Fits each authority's calculation parameters to its own published timetable.
//
// Reads official/samples.json (scripts/official_sources.py) and calculation.json; writes
// official/fit.json: for every authority, how well the parameters phones use now reproduce the
// official times, and the best-fitting parameters with how well they do. Deciding whether to apply
// them is scripts/watchdog.py's job - this only measures.
//
// The search is exact, not approximate: Adhan adds whole-minute adjustments to the unrounded time
// and then rounds (to the nearest minute, or up), so one unrounded calculation per day (and per
// twilight angle) gives the minute the app would show for every adjustment and rounding mode. Both
// the current and the chosen parameters are then checked end to end through Adhan itself, built
// the way the app builds them (CalculationMethodSelector.parametersFor).
//
// Usage: watchdog <samples.json> <calculation.json> <fit.json> [today, ISO date; default: today in UTC]

import com.batoulapps.adhan2.CalculationMethod
import com.batoulapps.adhan2.CalculationParameters
import com.batoulapps.adhan2.Coordinates
import com.batoulapps.adhan2.Madhab
import com.batoulapps.adhan2.PrayerAdjustments
import com.batoulapps.adhan2.PrayerTimes
import com.batoulapps.adhan2.data.DateComponents
import com.batoulapps.adhan2.model.Rounding
import java.io.File
import java.time.LocalDate
import java.time.LocalTime
import java.time.ZoneId
import kotlin.math.abs
import kotlin.math.roundToInt
import org.json.JSONArray
import org.json.JSONObject

/** How each fitted authority is built in the app before calculation.json applies (PrayerCalculationSource). */
private data class Authority(val base: CalculationMethod, val fajrAngle: Double? = null, val ishaAngle: Double? = null)

private val AUTHORITIES = mapOf(
    "JAKIM" to Authority(CalculationMethod.OTHER, 20.0, 18.0),
    "KEMENAG" to Authority(CalculationMethod.OTHER, 20.0, 18.0),
    "SINGAPORE" to Authority(CalculationMethod.SINGAPORE),
    "TURKEY" to Authority(CalculationMethod.TURKEY),
    "MOROCCO" to Authority(CalculationMethod.OTHER, 19.0, 17.0),
    "BOSNIA" to Authority(CalculationMethod.OTHER, 18.0, 17.0),
    "OMAN" to Authority(CalculationMethod.OTHER, 18.0, 18.0),
)

/**
 * Each authority's own published rule, independent of any timetable source: its twilight angles
 * (Turkey and Singapore: Adhan's method, adjustments included). A fit whose times move further than
 * watchdog.py allows from these is refused, so a wrong or tampered source - a mirror above all -
 * can never steer prayer times far, however gradually.
 */
private val ANCHORS = mapOf(
    "JAKIM" to (CalculationMethod.OTHER to (18.0 to 18.0)), // JAKIM's Subuh 18 since 2019, Isyak 18
    "KEMENAG" to (CalculationMethod.OTHER to (20.0 to 18.0)), // Kemenag's Subuh -20, Isya -18
    "SINGAPORE" to (CalculationMethod.SINGAPORE to null),
    "TURKEY" to (CalculationMethod.TURKEY to null),
    "MOROCCO" to (CalculationMethod.OTHER to (19.0 to 17.0)), // Habous's Fajr 19, Isha 17
    "BOSNIA" to (CalculationMethod.OTHER to (18.0 to 17.0)),
    "OMAN" to (CalculationMethod.OTHER to (18.0 to 18.0)),
)

// Safety limits: a fit outside them is never proposed (the watchdog keeps the current values).
private const val MIN_ANGLE = 12.0
private const val MAX_ANGLE = 20.0
private const val ANGLE_STEP = 0.1
private const val MAX_ADJUSTMENT = 10
// Fajr and Isha are moved by their angle; their minutes only add an authority's small safety
// margin. Without this cap a near-equator fit can trade a few degrees for ten minutes, which match
// equally well there and mean nothing.
private const val MAX_TWILIGHT_ADJUSTMENT = 5
// Fits within this share of samples of the best are as good as it: among them the one closest to
// what phones use now wins, so the parameters do not churn day to day.
private const val TIE_SHARE = 0.02
// The days every run fetches afresh (official_sources.py's default window, a week back to a month
// ahead) are "recent": a fit to them alone shows an authority that has just changed its rules,
// which a year of older days would otherwise outvote.
private const val RECENT_DAYS_BEFORE = 7L
private const val RECENT_DAYS_AFTER = 30L

private val PRAYERS = listOf("fajr", "sunrise", "dhuhr", "asr", "maghrib", "isha")

private data class Sample(val coordinates: Coordinates, val zone: ZoneId, val date: LocalDate, val official: List<Long>)

/** Whole parameter set the app would build: angles, per-prayer minutes, rounding. */
private data class Params(
    val fajrAngle: Double,
    val ishaAngle: Double,
    val ishaInterval: Int,
    val adjustments: List<Int>,
    val rounding: Rounding,
) {
    fun toJson(): JSONObject = JSONObject()
        .put("fajrAngle", fajrAngle)
        .put("ishaAngle", ishaAngle)
        .put("ishaInterval", ishaInterval)
        .put("adjustments", JSONObject().apply { PRAYERS.forEachIndexed { i, p -> put(p, adjustments[i]) } })
        .put("rounding", if (rounding == Rounding.UP) "up" else "nearest")
}

/** Per prayer: samples, exact matches, matches within a minute, largest gap in minutes. */
private data class Stat(val n: Int, val exact: Int, val within1: Int, val maxGap: Int) {
    fun toJson(): JSONObject = JSONObject().put("n", n).put("exact", exact).put("within1", within1).put("maxGap", maxGap)
}

fun main(args: Array<String>) {
    val samplesFile = JSONObject(File(args[0]).readText())
    val calculation = JSONObject(File(args[1]).readText())
    val methods = calculation.optJSONObject("methods") ?: JSONObject()
    val out = JSONObject().put("schemaVersion", 1)
    val today = args.getOrNull(3)?.let(LocalDate::parse) ?: LocalDate.now(java.time.ZoneOffset.UTC)
    val authorities = samplesFile.getJSONObject("authorities")
    for (key in authorities.keys().asSequence().sorted()) {
        val authority = AUTHORITIES[key] ?: continue
        val samples = readSamples(authorities.getJSONObject(key))
        val recent = samples.filter {
            !it.date.isBefore(today.minusDays(RECENT_DAYS_BEFORE)) && !it.date.isAfter(today.plusDays(RECENT_DAYS_AFTER))
        }
        val entry = JSONObject().put("samples", samples.size).put("recentSamples", recent.size)
        val current = currentParams(authority, methods.optJSONObject(key))
        entry.put("current", current.toJson())
            .put("currentStats", statsJson(evaluate(authority, current, samples)))
            .put("currentRecentStats", statsJson(evaluate(authority, current, recent)))
        val anchor = ANCHORS[key]?.let { (method, angles) ->
            method.parameters.let { base ->
                if (angles == null) base else base.copy(fajrAngle = angles.first, ishaAngle = angles.second)
            }.copy(madhab = Madhab.SHAFI)
        }
        val anchorTimes = anchor?.let { a -> samples.map { times(a, it) } }
        fun fromAnchor(p: Params): Int? = anchorTimes?.let { reference ->
            val params = adhanParams(authority, p)
            samples.indices.maxOfOrNull { i ->
                val shown = times(params, samples[i])
                shown.indices.maxOf { j -> (abs(shown[j] - reference[i][j]) / 60).toInt() }
            }
        }
        entry.put("currentFromAnchor", fromAnchor(current))
        runCatching { fit(authority, current, samples) }.getOrNull()?.let { fitted ->
            entry.put("candidateFromAnchor", fromAnchor(fitted))
            entry.put("candidate", fitted.toJson())
                .put("candidateStats", statsJson(evaluate(authority, fitted, samples)))
                .put("candidateRecentStats", statsJson(evaluate(authority, fitted, recent)))
        }
        // Minutes only: a few weeks cannot tell an angle from a minute offset (see the year-long
        // fit above), so the angles stay and the year-long fit moves them once the days pile up.
        runCatching { fit(authority, current, recent, keepAngles = true) }.getOrNull()?.let { fitted ->
            entry.put("recentCandidateFromAnchor", fromAnchor(fitted))
            entry.put("recentCandidate", fitted.toJson())
                .put("recentCandidateRecentStats", statsJson(evaluate(authority, fitted, recent)))
        }
        out.put(key, entry)
    }
    File(args[2]).writeText(out.toString(1) + "\n")
}

private fun readSamples(authority: JSONObject): List<Sample> {
    val result = mutableListOf<Sample>()
    val places = authority.getJSONArray("places")
    for (i in 0 until places.length()) {
        val place = places.getJSONObject(i)
        val zone = ZoneId.of(place.getString("timeZone"))
        val coordinates = Coordinates(place.getDouble("latitude"), place.getDouble("longitude"))
        val days = place.optJSONObject("days") ?: continue
        for (day in days.keys()) {
            val date = LocalDate.parse(day)
            val times = days.getJSONArray(day)
            val official = (0 until 6).map { j ->
                date.atTime(LocalTime.parse(times.getString(j))).atZone(zone).toEpochSecond() / 60
            }
            result += Sample(coordinates, zone, date, official)
        }
    }
    return result
}

/** The parameters phones use now: Adhan's method, the app's built-ins, then calculation.json. */
private fun currentParams(authority: Authority, file: JSONObject?): Params {
    val base = authority.base.parameters
    val adjustments = file?.optJSONObject("adjustments")?.let { a -> PRAYERS.map { a.optInt(it, 0) } }
        ?: base.methodAdjustments.let { listOf(it.fajr, it.sunrise, it.dhuhr, it.asr, it.maghrib, it.isha) }
    return Params(
        fajrAngle = file?.optDouble("fajrAngle")?.takeUnless { it.isNaN() } ?: authority.fajrAngle ?: base.fajrAngle,
        ishaAngle = file?.optDouble("ishaAngle")?.takeUnless { it.isNaN() } ?: authority.ishaAngle ?: base.ishaAngle,
        ishaInterval = file?.optInt("ishaInterval", base.ishaInterval) ?: base.ishaInterval,
        adjustments = adjustments,
        rounding = when (file?.optString("rounding")) {
            "up" -> Rounding.UP
            "nearest" -> Rounding.NEAREST
            else -> base.rounding
        },
    )
}

private fun adhanParams(authority: Authority, p: Params, rounding: Rounding = p.rounding, adjustments: List<Int> = p.adjustments) =
    authority.base.parameters.copy(
        fajrAngle = p.fajrAngle,
        ishaAngle = p.ishaAngle,
        ishaInterval = p.ishaInterval,
        methodAdjustments = PrayerAdjustments(adjustments[0], adjustments[1], adjustments[2], adjustments[3], adjustments[4], adjustments[5]),
        rounding = rounding,
        madhab = Madhab.SHAFI, // every fitted authority's country uses the standard Asr in the app
    )

@OptIn(kotlin.time.ExperimentalTime::class)
private fun times(params: CalculationParameters, s: Sample): List<Long> {
    val t = PrayerTimes(s.coordinates, DateComponents(s.date.year, s.date.monthValue, s.date.dayOfMonth), params)
    return listOf(t.fajr, t.sunrise, t.dhuhr, t.asr, t.maghrib, t.isha).map { it.epochSeconds }
}

/** End to end through Adhan: per prayer, how the minutes shown compare with the official ones. */
private fun evaluate(authority: Authority, p: Params, samples: List<Sample>): List<Stat> {
    val params = adhanParams(authority, p)
    val gaps = samples.map { s -> times(params, s).mapIndexed { i, t -> (t / 60 - s.official[i]).toInt() } }
    return (0 until 6).map { i ->
        val g = gaps.map { abs(it[i]) }
        Stat(g.size, g.count { it == 0 }, g.count { it <= 1 }, g.maxOrNull() ?: 0)
    }
}

private fun statsJson(stats: List<Stat>) = JSONObject().apply { PRAYERS.forEachIndexed { i, p -> put(p, stats[i].toJson()) } }

/** The minute Adhan shows for an unrounded time [seconds] after adding [adjustment] minutes. */
private fun shownMinute(seconds: Long, adjustment: Int, rounding: Rounding): Long {
    val t = seconds + adjustment * 60L
    val minute = Math.floorDiv(t, 60L)
    val second = Math.floorMod(t, 60L)
    return when (rounding) {
        Rounding.NEAREST -> minute + (second / 60f).roundToInt()
        Rounding.UP -> minute + if (second > 0) 1 else 0
        Rounding.NONE -> minute
    }
}

/** (gaps over a minute, inexact minutes) - smaller is better, compared in that order. */
private fun score(raw: List<Long>, official: List<Long>, adjustment: Int, rounding: Rounding): Pair<Int, Int> {
    var big = 0
    var inexact = 0
    for (i in raw.indices) {
        val gap = abs(shownMinute(raw[i], adjustment, rounding) - official[i])
        if (gap > 1) big++
        if (gap > 0) inexact++
    }
    return big to inexact
}

private data class Choice(val angle: Double?, val adjustment: Int, val score: Pair<Int, Int>)

private val choiceOrder = compareBy<Choice>({ it.score.first }, { it.score.second })

private fun fit(authority: Authority, current: Params, samples: List<Sample>, keepAngles: Boolean = false): Params? {
    if (samples.isEmpty()) return null
    val angles = if (keepAngles) {
        listOf(current.fajrAngle, current.ishaAngle).distinct()
    } else {
        generateSequence(MIN_ANGLE) { (it + ANGLE_STEP).let { a -> (a * 10).roundToInt() / 10.0 } }
            .takeWhile { it <= MAX_ANGLE + 1e-9 }.toList()
    }
    val unrounded = { fajr: Double, isha: Double ->
        val p = current.copy(fajrAngle = fajr, ishaAngle = isha, ishaInterval = 0)
        val params = adhanParams(authority, p, Rounding.NONE, List(6) { 0 })
        samples.map { times(params, it) }
    }
    // Sunrise to Maghrib do not depend on the angles; Fajr and Isha each depend on their own only.
    val byAngle = angles.associateWith { a -> unrounded(a, a) }
    val fixed = byAngle.getValue(angles.first())
    val official = (0 until 6).map { i -> samples.map { it.official[i] } }

    var best: Pair<Params, Pair<Int, Int>>? = null
    for (rounding in listOf(Rounding.NEAREST, Rounding.UP)) {
        val choices = (0 until 6).map { i ->
            val candidates = mutableListOf<Choice>()
            val angleOptions: List<Double?> = when {
                keepAngles && i == 0 -> listOf(current.fajrAngle)
                keepAngles && i == 5 -> listOf(current.ishaAngle)
                i == 0 || i == 5 -> angles
                else -> listOf(null)
            }
            for (angle in angleOptions) {
                val raw = (if (angle == null) fixed else byAngle.getValue(angle)).map { it[i] }
                val limit = if (angle == null || keepAngles) MAX_ADJUSTMENT else MAX_TWILIGHT_ADJUSTMENT
                for (k in -limit..limit) {
                    candidates += Choice(angle, k, score(raw, official[i], k, rounding))
                }
            }
            // Everything about as good as the best ties; ties go to the value closest to what phones
            // use now (no churn), then the smaller adjustment.
            val bestScore = candidates.minWith(choiceOrder).score
            val tie = kotlin.math.ceil(samples.size * TIE_SHARE).toInt()
            val currentAngle = if (i == 0) current.fajrAngle else current.ishaAngle
            candidates
                .filter { it.score.first == bestScore.first && it.score.second <= bestScore.second + tie }
                .minWith(
                    compareBy<Choice> { c -> c.angle?.let { abs(it - currentAngle) } ?: 0.0 }
                        .thenBy { c -> abs(c.adjustment - current.adjustments[i]) }
                        .thenBy { c -> abs(c.adjustment) }
                )
        }
        val total = choices.fold(0 to 0) { acc, c -> (acc.first + c.score.first) to (acc.second + c.score.second) }
        val params = Params(
            fajrAngle = choices[0].angle!!,
            ishaAngle = choices[5].angle!!,
            ishaInterval = 0,
            adjustments = choices.map { it.adjustment },
            rounding = rounding,
        )
        val better = best == null ||
            total.first < best.second.first ||
            (total.first == best.second.first && total.second < best.second.second) ||
            (total == best.second && rounding == current.rounding)
        if (better) best = params to total
    }
    return best?.first
}
