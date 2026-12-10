package ru.gistrueapi.warehouse

import android.security.NetworkSecurityPolicy
import org.junit.Assert.*
import org.junit.Assume.assumeTrue
import org.junit.Test
import java.net.URI

class OfficeLanPolicyTest {
    @Test fun platformAllowsOnlyConfiguredOfficeHttpHost() {
        assumeTrue(!BuildConfig.HOME_TEST && BuildConfig.OFFICE_HTTP_ORIGIN.isNotEmpty())
        val host=URI(BuildConfig.OFFICE_HTTP_ORIGIN).host
        val policy=NetworkSecurityPolicy.getInstance()
        assertTrue(policy.isCleartextTrafficPermitted(host))
        assertFalse(policy.isCleartextTrafficPermitted("example.com"))
        assertFalse(policy.isCleartextTrafficPermitted(if(host=="10.0.0.1") "10.0.0.2" else "10.0.0.1"))
    }
}
