package ru.gistrueapi.warehouse

import android.app.Activity
import android.app.ActivityManager
import android.app.KeyguardManager
import android.app.admin.DeviceAdminReceiver
import android.app.admin.DevicePolicyManager
import android.content.*
import android.os.Build
import android.os.UserManager
import android.os.PowerManager
import android.provider.Settings

class WarehouseAdminReceiver : DeviceAdminReceiver()

/** Enabled only by explicit device-owner provisioning; ordinary installs stay unmanaged. */
object KioskPolicy {
    private fun manager(c: Context) = c.getSystemService(DevicePolicyManager::class.java)
    private fun admin(c: Context) = ComponentName(c, WarehouseAdminReceiver::class.java)
    private fun prefs(c: Context) = c.getSharedPreferences("installation", Context.MODE_PRIVATE)
    private fun bootCount(c: Context) = Settings.Global.getInt(c.contentResolver, Settings.Global.BOOT_COUNT, -1)
    fun managed(c: Context) = !BuildConfig.HOME_TEST && manager(c).isDeviceOwnerApp(c.packageName)
    private fun homeFilter() = IntentFilter(Intent.ACTION_MAIN).apply {
        addCategory(Intent.CATEGORY_HOME); addCategory(Intent.CATEGORY_DEFAULT)
    }
    private fun restrictions() = mutableListOf(UserManager.DISALLOW_SAFE_BOOT, UserManager.DISALLOW_ADD_USER).apply {
        if (Build.VERSION.SDK_INT >= 28) add(UserManager.DISALLOW_SYSTEM_ERROR_DIALOGS)
    }
    private fun androidHome(c: Context): ComponentName {
        prefs(c).getString("androidHome", null)?.let { return requireNotNull(ComponentName.unflattenFromString(it)) }
        val intent = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_HOME)
        val candidates = c.packageManager.queryIntentActivities(intent, 0).map { it.activityInfo }
            .filter { it.packageName != c.packageName && it.packageName != "com.xcheng.mobilemanager" && it.exported && it.enabled }
        val selected = candidates.firstOrNull { it.packageName == "com.android.launcher3" }
            ?: candidates.firstOrNull() ?: error("Не найден домашний экран Android для администратора")
        return ComponentName(selected.packageName, selected.name).also {
            check(prefs(c).edit().putString("androidHome", it.flattenToString()).commit())
        }
    }
    fun launch(c: Context) {
        if (!managed(c) || !prefs(c).contains("pin")) return
        // A delayed BOOT_COMPLETED must respect a PIN-authorized maintenance
        // session opened after Warehouse already started in this same boot.
        if (prefs(c).getBoolean("androidMaintenance", false) && prefs(c).getInt("kioskBoot", -2) == bootCount(c)) return
        prefs(c).edit().putBoolean("androidMaintenance", false).commit()
        configure(c)
        c.startActivity(Intent(c, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP))
    }
    fun begin(a: Activity) {
        if (!managed(a) || !prefs(a).contains("pin") || prefs(a).getBoolean("androidMaintenance", false)) return
        configure(a)
        if (!a.getSystemService(KeyguardManager::class.java).isKeyguardLocked &&
            a.getSystemService(ActivityManager::class.java).lockTaskModeState != ActivityManager.LOCK_TASK_MODE_LOCKED) a.startLockTask()
    }
    private fun configure(c: Context) {
        val launcher=androidHome(c) // Verify a recovery launcher before applying any restriction.
        val dpm=manager(c); val who=admin(c)
        dpm.setLockTaskPackages(who, arrayOf(c.packageName))
        if (Build.VERSION.SDK_INT >= 28) dpm.setLockTaskFeatures(who, DevicePolicyManager.LOCK_TASK_FEATURE_NONE)
        dpm.setStatusBarDisabled(who, true)
        dpm.setKeyguardDisabled(who, true)
        restrictions().forEach { dpm.addUserRestriction(who, it) }
        // Keep Quickstep installed and visible to Android during boot. Hiding it
        // prevents S55 from assigning its Recents UID, so the admin desktop later
        // crashes in TouchInteractionService (MANAGE_ACTIVITY_TASKS denied).
        // Lock Task restricts access; persistent HOME and the foreground guard
        // keep the work app in front without breaking the system launcher.
        if (dpm.isApplicationHidden(who, launcher.packageName)) dpm.setApplicationHidden(who, launcher.packageName, false)
        dpm.clearPackagePersistentPreferredActivities(who, launcher.packageName)
        dpm.addPersistentPreferredActivity(who, homeFilter(), ComponentName(c, MainActivity::class.java))
        prefs(c).edit().putInt("kioskBoot", bootCount(c)).commit()
    }
    fun restoreForeground(a: Activity) {
        if (managed(a) && !prefs(a).getBoolean("androidMaintenance", false) &&
            a.getSystemService(PowerManager::class.java).isInteractive && !a.isFinishing && !a.isDestroyed) {
            a.startActivity(Intent(a, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_REORDER_TO_FRONT or Intent.FLAG_ACTIVITY_SINGLE_TOP))
        }
    }
    /** Called exclusively from settings after the native PIN check. No exported exit command. */
    fun exitToAndroid(a: Activity) {
        android.util.Log.i("WarehouseKiosk", "admin exit requested, task=${a.taskId}")
        check(managed(a))
        val launcher=androidHome(a); val dpm=manager(a);val who=admin(a)
        check(prefs(a).edit().putBoolean("androidMaintenance", true).commit())
        a.stopLockTask()
        dpm.setLockTaskPackages(who, emptyArray())
        dpm.setStatusBarDisabled(who, false)
        restrictions().forEach { dpm.clearUserRestriction(who, it) }
        if (dpm.isApplicationHidden(who, launcher.packageName)) dpm.setApplicationHidden(who, launcher.packageName, false)
        check(!dpm.isApplicationHidden(who, launcher.packageName)) { "Не удалось восстановить домашний экран Android" }
        android.util.Log.i("WarehouseKiosk", "admin desktop restored: ${launcher.flattenToString()}")
        // Unhiding Quickstep changes the HOME candidate set on S55 and can reset
        // the vendor's preferred handler. Reassert HOME after restoring the package.
        dpm.clearPackagePersistentPreferredActivities(who, launcher.packageName)
        dpm.addPersistentPreferredActivity(who, homeFilter(), ComponentName(a, MainActivity::class.java))
        // Keep Warehouse as persistent HOME even during maintenance. Otherwise the
        // vendor's delayed BOOT_COMPLETED can expose the Android desktop after reboot.
        // A HOME task cannot be moved behind itself. Launch the admin desktop
        // while this activity is still foreground; moving it first loses the launch on S55.
        // Open the explicit admin desktop as a normal task; Warehouse retains the HOME role.
        val intent=Intent(Intent.ACTION_MAIN).setComponent(launcher)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_RESET_TASK_IF_NEEDED)
        // S55 reports the package unhidden before PACKAGE_ADDED/Quickstep is ready.
        // An immediate start can silently return without opening an Activity.
        val handler=android.os.Handler(android.os.Looper.getMainLooper())
        val openDesktop=object : Runnable {
            var attempts=0
            override fun run() {
                if (a.isFinishing || a.isDestroyed || !prefs(a).getBoolean("androidMaintenance", false)) return
                if (attempts>0 && !a.hasWindowFocus()) return
                attempts++
                android.util.Log.i("WarehouseKiosk", "launching admin desktop, attempt=$attempts: $intent")
                a.applicationContext.startActivity(intent)
                if (attempts<4) handler.postDelayed(this, 600)
            }
        }
        handler.postDelayed(openDesktop, 500)
    }
}

class WarehouseBootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action == Intent.ACTION_BOOT_COMPLETED || intent.action == Intent.ACTION_MY_PACKAGE_REPLACED) KioskPolicy.launch(context)
    }
}
