from django.utils.deprecation import MiddlewareMixin


class PreventAuthenticatedPageCacheMiddleware(MiddlewareMixin):
    """Prevent browsers from caching authenticated pages.

    This helps ensure that after leaving the site or logging out, the user is
    redirected to the login page instead of seeing a stale protected page.
    """

    def process_response(self, request, response):
        if getattr(request, 'user', None) and request.user.is_authenticated:
            response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
            response['Pragma'] = 'no-cache'
            response['Expires'] = '0'
        return response
