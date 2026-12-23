from django.conf import settings
from rest_framework.throttling import ScopedRateThrottle

from keys.protocol import audit_log


class BundleThrottle(ScopedRateThrottle):
    """
    Per-user rate limit for the PreKeyBundle endpoints (audit S4). Every bundle handed out consumes one of the
    target's one-time PreKeys, so an unmetered caller can drain pools.

    Shadow mode (settings.ENFORCE_BUNDLE_THROTTLE off): the limit is evaluated and a hit is logged, but the request
    is served. Enforcing: DRF answers 429. The rate is settings.BUNDLE_THROTTLE_RATE, scope `bundle`.
    """

    def allow_request(self, request, view):
        if super().allow_request(request, view):
            return True
        audit_log.warning('bundle throttle %s user=%s path=%s rate=%s',
                          'denied' if settings.ENFORCE_BUNDLE_THROTTLE else 'would deny',
                          getattr(request.user, 'id', None), request.path, self.rate)
        return not settings.ENFORCE_BUNDLE_THROTTLE
