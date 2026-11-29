import traceback
from flask import render_template, request, current_app, jsonify
from flask_wtf.csrf import CSRFError
from flask_login import current_user
import json
import threading
import time


SENSITIVE_FORM_FIELD_PARTS = (
    'password',
    'passwd',
    'token',
    'secret',
    'api_key',
    'apikey',
    'access_key',
    'private_key',
)
REDACTED_VALUE = '[redacted]'
SENSITIVE_HEADER_NAMES = {
    'authorization',
    'cookie',
    'proxy-authorization',
    'set-cookie',
}


def _is_sensitive_key(key):
    normalized_key = str(key).lower()
    normalized_field_key = normalized_key.replace('-', '_').replace(' ', '_')
    return (
        normalized_key in SENSITIVE_HEADER_NAMES
        or any(
            part in normalized_key or part in normalized_field_key
            for part in SENSITIVE_FORM_FIELD_PARTS
        )
    )


def redact_sensitive_form_data(form_data):
    """Return form data with credentials and secret-like fields redacted."""
    redacted = {}
    for key, value in form_data.items():
        if _is_sensitive_key(key):
            redacted[key] = REDACTED_VALUE
        else:
            redacted[key] = value
    return redacted


def redact_sensitive_payload(payload):
    """Recursively redact secret-like fields in request debug payloads."""
    if isinstance(payload, dict):
        return {
            key: REDACTED_VALUE if _is_sensitive_key(key) else redact_sensitive_payload(value)
            for key, value in payload.items()
        }
    if isinstance(payload, list):
        return [redact_sensitive_payload(value) for value in payload]
    return payload


def redact_sensitive_headers(headers):
    """Return request headers with credential-bearing values redacted."""
    return {
        key: REDACTED_VALUE if _is_sensitive_key(key) else value
        for key, value in headers.items()
    }


FRIENDLY_ERROR_FIELD_LIMIT = 500
_FRIENDLY_ERROR_CALLS = {}
_FRIENDLY_ERROR_LOCK = threading.Lock()


def _clip(value, default, limit=FRIENDLY_ERROR_FIELD_LIMIT):
    """Return ``value`` as a string truncated to ``limit`` characters."""
    if value is None or value == '':
        return default
    return str(value)[:limit]


def _friendly_error_rate_limited(app, user_key):
    """Record a friendly-error call and return True when the user is over the limit.

    Limit and window come from ``FRIENDLY_ERROR_RATE_LIMIT`` (calls) and
    ``FRIENDLY_ERROR_RATE_WINDOW`` (seconds); defaults are 10 calls per 60 s.
    The counter is per process, which is enough to stop a single client from
    burning the OpenAI budget.
    """
    max_calls = int(app.config.get('FRIENDLY_ERROR_RATE_LIMIT', 10))
    window = float(app.config.get('FRIENDLY_ERROR_RATE_WINDOW', 60))
    if max_calls <= 0:
        return False
    now = time.monotonic()
    with _FRIENDLY_ERROR_LOCK:
        for key, calls in list(_FRIENDLY_ERROR_CALLS.items()):
            recent = [stamp for stamp in calls if now - stamp < window]
            if recent:
                _FRIENDLY_ERROR_CALLS[key] = recent
            else:
                _FRIENDLY_ERROR_CALLS.pop(key, None)
        calls = _FRIENDLY_ERROR_CALLS.setdefault(str(user_key), [])
        if len(calls) >= max_calls:
            return True
        calls.append(now)
    return False


def generate_friendly_error_message(error_info, app=None):
    """
    Generate a user-friendly error message using OpenAI
    
    Args:
        error_info (dict): Information about the error
        app: Flask application instance
    
    Returns:
        str: User-friendly error message or None if generation fails
    """
    if not app:
        app = current_app
    
    try:
        # Get OpenAI API details
        openai_api_key = app.config.get('OPENAI_API_KEY')
        openai_url = app.config.get('OPENAI_URL')
        openai_model = app.config.get('OPENAI_MODEL')
        
        if not openai_api_key or not openai_model:
            app.logger.warning("OpenAI credentials not configured for error messages")
            return None

        import openai

        # Configure OpenAI API
        openai.api_key = openai_api_key
        if openai_url:
            if hasattr(openai, 'base_url'):  # New OpenAI API client (>= 1.0.0)
                openai.base_url = openai_url
            else:  # Old OpenAI API client (< 1.0.0)
                openai.api_base = openai_url
        
        # Create a meaningful prompt with the error information
        prompt = f"""
        Generate a user-friendly, helpful explanation for this technical error:
        Error Type: {error_info.get('error_type', 'Unknown Error')}
        Error Message: {error_info.get('error_message', 'No specific message available')}
        Error Code: {error_info.get('code', 'Unknown')}
        
        The explanation should:
        1. Be written in simple, non-technical language
        2. Explain what might have happened
        3. Suggest possible solutions or next steps
        4. Be concise (max 2-3 sentences)
        5. Be friendly and reassuring
        
        Return just the friendly explanation without any additional text.
        """
        
        app.logger.info(f"Requesting friendly error message from OpenAI")
        content = None
        
        # Call OpenAI based on library version
        if hasattr(openai, 'chat') and hasattr(openai.chat, 'completions'):
            # New OpenAI API client (>= 1.0.0)
            try:
                response = openai.chat.completions.create(
                    model=openai_model,
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=150,
                    temperature=0.7
                )
                
                if response and hasattr(response, 'choices') and response.choices:
                    content = response.choices[0].message.content
                    app.logger.info(f"Received friendly error message from OpenAI")
            except Exception as e:
                app.logger.error(f"OpenAI chat completions error: {e}")
        else:
            # Old OpenAI API client (< 1.0.0)
            try:
                response = openai.Completion.create(
                    engine=openai_model,
                    prompt=prompt,
                    max_tokens=150,
                    temperature=0.7
                )
                
                if response and hasattr(response, 'choices') and len(response.choices) > 0:
                    content = response.choices[0].text.strip()
                    app.logger.info(f"Received friendly error message from OpenAI")
            except Exception as e:
                app.logger.error(f"OpenAI completion error: {e}")
        
        # Return the friendly message if available
        if content:
            return content.strip()
            
    except Exception as e:
        app.logger.error(f"Error generating friendly error message: {e}")
    
    return None

def register_error_handlers(app):
    """Register error handlers with the Flask application."""
    
    # Add endpoint to get friendly error message asynchronously
    @app.route('/api/friendly-error', methods=['POST'])
    def get_friendly_error_message():
        """Return an LLM-generated friendly explanation of an error page.

        Only signed-in users may trigger the LLM call; the request is CSRF
        protected, rate limited per user and its fields are truncated.
        """
        if not current_user.is_authenticated:
            return jsonify({'success': False, 'message': 'Login required'}), 401
        if _friendly_error_rate_limited(app, current_user.get_id()):
            return jsonify({'success': False, 'message': 'Too many requests'}), 429
        try:
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                data = {}
            error_info = {
                'error_type': _clip(data.get('error_type'), 'Unknown Error'),
                'error_message': _clip(data.get('error_message'),
                                       'No specific message available'),
                'code': _clip(data.get('code'), 'Unknown', limit=16),
            }

            friendly_message = generate_friendly_error_message(error_info, app)

            if friendly_message:
                return jsonify({'success': True, 'message': friendly_message})
            else:
                return jsonify({'success': False, 'message': 'Could not generate a friendly message'}), 500
        except Exception as e:
            app.logger.error("Error in friendly error API: %s", e, exc_info=True)
            return jsonify({
                'success': False,
                'message': 'Could not generate a friendly message',
            }), 500

    @app.errorhandler(400)
    def bad_request_error(error):
        return handle_error(error, 400, "Bad Request")
    
    @app.errorhandler(401)
    def unauthorized_error(error):
        return handle_error(error, 401, "Unauthorized")
    
    @app.errorhandler(403)
    def forbidden_error(error):
        return handle_error(error, 403, "Forbidden")
    
    @app.errorhandler(404)
    def not_found_error(error):
        return handle_error(error, 404, "Page Not Found")
    
    @app.errorhandler(405)
    def method_not_allowed_error(error):
        return handle_error(error, 405, "Method Not Allowed")
    
    @app.errorhandler(429)
    def too_many_requests_error(error):
        return handle_error(error, 429, "Too Many Requests")
    
    @app.errorhandler(500)
    def internal_server_error(error):
        return handle_error(error, 500, "Internal Server Error")
    
    @app.errorhandler(CSRFError)
    def handle_csrf_error(error):
        return handle_error(error, 400, "CSRF Error")
    
    # Add this to ensure other errors are also captured
    @app.errorhandler(Exception)
    def unhandled_exception(error):
        app.logger.error(f"Unhandled Exception: {error}")
        return handle_error(error, 500, "Internal Server Error")


def handle_error(error, code, default_message):
    """
    Common error handler that renders the error.html template with appropriate context
    """
    show_admin_debug = (
        current_user.is_authenticated
        and getattr(current_user, 'is_admin', False)
    )
    raw_message = getattr(error, 'description', str(error)) or default_message
    message = raw_message if (show_admin_debug or code < 500) else default_message
    
    # Prepare debug info for admins only.
    debug_info = None
    tb = None
    
    if show_admin_debug:
        # Include request details in debug info
        debug_info = {
            'error_type': error.__class__.__name__,
            'request_path': request.path,
            'request_method': request.method,
            'request_headers': redact_sensitive_headers(request.headers),
            'request_args': redact_sensitive_payload(request.args.to_dict(flat=False)),
        }
        
        # Include POST data if it's form data (not for file uploads)
        request_content_type = request.content_type or ''
        if request.form and 'multipart/form-data' not in request_content_type:
            debug_info['request_form'] = redact_sensitive_form_data(request.form.to_dict())
            
        # Include JSON data if applicable
        if request.is_json:
            try:
                debug_info['request_json'] = redact_sensitive_payload(request.get_json())
            except Exception:
                debug_info['request_json'] = 'Invalid JSON'
        
        # Get traceback for more detailed debugging
        tb = traceback.format_exc() if code == 500 else None
        
        # Convert debug_info to formatted string for template
        debug_info_str = json.dumps(debug_info, indent=2)
    
    # We'll pass the error info to the template so JavaScript can request a friendly message
    error_type = (
        error.__class__.__name__
        if (show_admin_debug or code < 500)
        else default_message
    )
    error_info_for_js = json.dumps({
        'error_type': error_type,
        'error_message': message,
        'code': code
    })
    
    # Render the template with all necessary information
    return render_template(
        'error.html',
        message=message,  # Original technical message
        code=code,
        debug_info=debug_info_str if 'debug_info_str' in locals() else None,
        traceback=tb,
        error_info_for_js=error_info_for_js  # Error info for JavaScript to use
    ), code
