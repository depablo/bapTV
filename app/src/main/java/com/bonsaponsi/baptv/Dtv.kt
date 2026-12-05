package com.bonsaponsi.baptv

import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.media.tv.TvContract
import android.media.tv.TvInputInfo
import android.media.tv.TvInputManager

/**
 * Constants of the Google DTV ("CBS") stack used on Android TV 11 set-top boxes:
 * the TIF input `com.google.android.tv.dtvinput` and the data provider `com.google.android.tv.dtvprovider`.
 */
object Dtv {
    const val DTV_INPUT_PACKAGE = "com.google.android.tv.dtvinput"
    const val DTV_PROVIDER_PACKAGE = "com.google.android.tv.dtvprovider.service"
    const val DTV_SETUP_DEMO_PACKAGE = "com.google.android.tv.dtvsetup.demo"

    /** Packages whose state goes into the diagnostics report. */
    val RELATED_PACKAGES = listOf(
        DTV_INPUT_PACKAGE,
        DTV_PROVIDER_PACKAGE,
        DTV_SETUP_DEMO_PACKAGE,
        "com.google.android.tv.teletextservice",
        "com.android.providers.tv",
        "com.droidlogic.tvinput",
        "com.droidlogic.android.tv",
    )

    /**
     * Channel installer service of the dtvinput input. It is exported without permissions: on start
     * it stores the extras ("params") and starts the scan by itself once the tuner is ready.
     */
    val INSTALLER_SERVICE = ComponentName(DTV_INPUT_PACKAGE, "com.google.android.tv.dtvinput.setup.InstallerService")

    const val ACTION_START_INSTALL = "com.google.android.tv.dtvscan.action.ACTION_START_INSTALL"
    const val ACTION_CANCEL_INSTALL = "com.google.android.tv.dtvscan.action.ACTION_CANCEL_INSTALL"
    const val ACTION_INSTALL_EVENT = "com.google.android.tv.dtvscan.INSTALL_EVENT"
    const val ACTION_UNINSTALL_EVENT = "com.google.android.tv.dtvscan.UNINSTALL_EVENT"
    const val ACTION_SETUP_READY = "com.google.android.tv.dtvinput.setup.READY"
    const val ACTION_START_WATCHING_UPDATE = "com.google.android.tv.dtvinput.setup.NOTIFY_START_WATCHING_SERVICE_UPDATE"
    const val ACTION_END_WATCHING_UPDATE = "com.google.android.tv.dtvinput.setup.NOTIFY_END_WATCHING_SERVICE_UPDATE"
    const val EXTRA_PARAMS = "params"
    const val EXTRA_PROGRESS = "progress"
    const val EXTRA_CHANNEL_COUNT = "nb_channels"
    const val EXTRA_STATUS = "status"

    const val PERMISSION_INSTALL_TV_CHANNELS = "com.google.android.tv.dtvinput.permission.INSTALL_TV_CHANNELS"
    const val PERMISSION_READ_EPG = "com.android.providers.tv.permission.READ_EPG_DATA"
    /**
     * Reading channels and TV guide data of other inputs. TvProvider in Android 11 (emulator) checks this permission
     * (dangerous type), not READ_EPG_DATA – without it the app sees only its own rows.
     */
    const val PERMISSION_READ_TV_LISTINGS = "android.permission.READ_TV_LISTINGS"

    /** Channel list permission to request on this system (the newer one, if the system knows it). */
    fun listingsPermission(context: Context): String =
        if (runCatching { context.packageManager.getPermissionInfo(PERMISSION_READ_TV_LISTINGS, 0) }.isSuccess) PERMISSION_READ_TV_LISTINGS
        else PERMISSION_READ_EPG
    const val PERMISSION_DTV_PROVIDER_READ = "com.google.android.tv.dtvprovider.permission.READ"


    const val PROVIDER_AUTHORITY = "content://com.google.android.tv.dtvprovider"
    const val STREAMERS_URI = "$PROVIDER_AUTHORITY/streamers"
    const val TVSETTINGS_URI = "$PROVIDER_AUTHORITY/tvsettings"
    val PROVIDER_TABLES = listOf("streamers", "players", "tvprobes", "tvsettings")

    /** Terrestrial tuner LNA setting, read by DtvTerrestrialSetup: "true"/"false". */
    const val KEY_LNA = "lna.enabled"

    /**
     * Permission we require from the sender of scan events (INSTALL_EVENT etc.) so that another app
     * cannot spoof them (a dynamic receiver with targetSdk 29 is exported). dtvinput itself
     * defines and holds it; if it did not on other hardware – null (no restriction, otherwise events would not arrive).
     */
    fun eventSenderPermission(context: Context): String? =
        PERMISSION_INSTALL_TV_CHANNELS.takeIf {
            context.packageManager.checkPermission(it, DTV_INPUT_PACKAGE) == android.content.pm.PackageManager.PERMISSION_GRANTED
        }

    /**
     * All extras of a dtvinput broadcast for the log, `{key=value, …}`. The values have different, undocumented
     * types, so the untyped (deprecated) Bundle.get is the only way to read them.
     */
    @Suppress("DEPRECATION")
    fun describeExtras(intent: android.content.Intent): String =
        intent.extras?.let { extras -> extras.keySet().joinToString(", ", "{", "}") { "$it=${extras.get(it)}" } } ?: "{}"

    /**
     * Registers for dtvinput's scan broadcasts (sent by another app, so exported – required from Android 14), only
     * from a sender holding [eventSenderPermission] when dtvinput has it.
     */
    @android.annotation.SuppressLint("UnspecifiedRegisterReceiverFlag") // the flag is passed where it exists (Android 13+)
    fun registerEvents(context: Context, receiver: android.content.BroadcastReceiver, filter: android.content.IntentFilter, handler: android.os.Handler? = null) {
        val permission = eventSenderPermission(context)
        if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.TIRAMISU) {
            context.registerReceiver(receiver, filter, permission, handler, Context.RECEIVER_EXPORTED)
        } else {
            context.registerReceiver(receiver, filter, permission, handler)
        }
    }

    /**
     * Returns the TV input that handles terrestrial TV. The CBS input is preferred; on another manufacturer – a
     * TUNER-type input of the device itself (bound to tuner hardware, or from a system app) before ones from
     * installed apps (IPTV players, TIF samples), which come first in the list on some boxes.
     */
    fun findTunerInput(context: Context): TvInputInfo? {
        if (simulateNoTuner(context)) return null
        val manager = context.getSystemService(Context.TV_INPUT_SERVICE) as? TvInputManager ?: return null
        val inputs = manager.tvInputList
        inputs.firstOrNull { it.serviceInfo.packageName == DTV_INPUT_PACKAGE }?.let { return it }
        // The app's own internet input ([IptvInputService]) is a TUNER-type input too – never the broadcast tuner.
        // Matched by class, so a debug build installed next to the release one skips that one's input as well.
        val tuners = inputs.filter { it.type == TvInputInfo.TYPE_TUNER && !it.isPassthroughInput && it.serviceInfo.name != IptvInputService::class.java.name }
        val devices = tuners.filter { isDeviceInput(it) }
        // A device can have several of its own TUNER inputs, for example a CAM module's channel list next to the
        // terrestrial tuner (Sony BRAVIA: the CAM list came first and had no channels). A hardware input (HW id)
        // beats a system app's input (Google Play Movies on Sagemcom DCTIW362 also counts as a device input and
        // has one channel, which tied with the real tuner and won by list order). Then the input with broadcast
        // channels (Play Movies' only channel is TYPE_OTHER: on Canal+ Box, with no HW id, it tied with Skyworth's
        // 66 DVB-T channels), then a terrestrial one; on a tie the input with more broadcast channels, then the
        // list order.
        if (devices.size > 1) {
            return devices.map { it to countBroadcastChannels(context, it.id) }
                .maxWithOrNull(compareBy<Pair<TvInputInfo, Int>> { (input, channels) -> tunerScore(input, channels) }.thenBy { it.second })
                ?.first
        }
        return devices.firstOrNull() ?: tuners.firstOrNull()
    }

    private fun tunerScore(input: TvInputInfo, broadcastChannels: Int): Int =
        (if (isHardwareInput(input)) 4 else 0) +
            (if (broadcastChannels > 0) 2 else 0) +
            (if (input.serviceInfo.name.contains("Terr")) 1 else 0)

    /**
     * The input's channels that are broadcast services: not TYPE_OTHER (an app's own stream, like Play Movies'
     * "Filmy Play") nor TYPE_PREVIEW (launcher rows). Counted here rather than filtered with a selection, which
     * TvProvider may restrict for other apps' rows.
     */
    private fun countBroadcastChannels(context: Context, inputId: String): Int = runCatching {
        context.contentResolver.query(TvContract.buildChannelsUriForInput(inputId), arrayOf(TvContract.Channels.COLUMN_TYPE), null, null, null)
            ?.use { cursor ->
                var count = 0
                while (cursor.moveToNext()) {
                    val type = cursor.getString(0)
                    if (type != TvContract.Channels.TYPE_OTHER && type != TvContract.Channels.TYPE_PREVIEW) count++
                }
                count
            } ?: 0
    }.getOrDefault(0)

    /**
     * The input belongs to the device: the system builds a hardware input's id as "<service>/HW<device id>", and
     * the manufacturer's inputs come with the system image.
     */
    private fun isDeviceInput(input: TvInputInfo): Boolean =
        isHardwareInput(input) ||
            (input.serviceInfo.applicationInfo.flags and (ApplicationInfo.FLAG_SYSTEM or ApplicationInfo.FLAG_UPDATED_SYSTEM_APP)) != 0

    /** Bound to tuner hardware: the system's id ends with "/HW<device id>". */
    private fun isHardwareInput(input: TvInputInfo): Boolean = input.id.substringAfterLast('/').startsWith("HW")

    /** Debug builds only: pretend there is no tuner (POST /debug/no-tuner) to test the internet-only mode. */
    private fun simulateNoTuner(context: Context) =
        BuildConfig.DEBUG && context.getSharedPreferences("debug", Context.MODE_PRIVATE).getBoolean("no_tuner", false)

    /**
     * Sends a request ([EXTRA_PARAMS]) to dtvinput's InstallerService: scan, json install, single frequency.
     * Plain startService – with startForegroundService a service that is already running would not call
     * startForeground() and the system would kill it; that one is only the fallback when a background start is
     * refused. Returns the started component, null when the service does not exist.
     */
    fun startInstaller(context: Context, params: String): ComponentName? {
        val intent = Intent().setComponent(INSTALLER_SERVICE).putExtra(EXTRA_PARAMS, params)
        return try {
            context.startService(intent)
        } catch (e: IllegalStateException) {
            DebugLog.warn("Dtv", "startService rejected (${e.message}), trying startForegroundService")
            context.startForegroundService(intent)
        }
    }

    @android.annotation.SuppressLint("ApplySharedPref") // a restart (process kill) usually follows at once
    fun setSimulateNoTuner(context: Context, on: Boolean) {
        context.getSharedPreferences("debug", Context.MODE_PRIVATE).edit().putBoolean("no_tuner", on).commit()
    }
}
