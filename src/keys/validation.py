"""
Shape checks for the key endpoints (audit S7). Everything the client uploads as key material is base64 of a known
byte length and ids are small non-negative integers; a request that does not match is answered 400 before anything
is stored. The checks accept the request as the handlers send it (snake-cased bodies) and are deliberately literal:
they refuse shapes the clients never produce, they do not interpret the material.
"""
import re

from rest_framework.exceptions import ValidationError

BASE64 = re.compile(r'^[A-Za-z0-9+/]+={0,2}$')
# Base64 lengths of the byte sizes the clients produce: 33-byte public keys, 64-byte signatures, 32-byte salts, and
# a 16-byte IV plus a 32-byte private key padded to 48 bytes (64 bytes) for the cipher.
PUBLIC_KEY = 44
SIGNATURE = 88
SALT = 44
CIPHER = 88
MAX_KEY_ID = 2 ** 31 - 1
STICK_ID = re.compile(r'^[0-9a-fA-F-]{36}\d{1,9}$')
MAX_SENDER_KEY = 500
# Keys uploaded in one request. Prekey refills are a few dozen; registration uploads ten.
MAX_LIST = 500
# Targets of one bundle or sender-key request. A profile share reaches every connection of the caller at once, so
# this is bounded by the largest connection list the app allows, not by a typical request.
MAX_ID_LIST = 5000


def _fail(field, why):
    raise ValidationError({field: why})


def base64_field(data, field, length):
    value = data.get(field)
    if not isinstance(value, str) or len(value) != length or not BASE64.match(value):
        _fail(field, 'expected base64 of %d characters' % length)
    return value


def int_field(data, field, maximum=MAX_KEY_ID):
    value = data.get(field)
    if isinstance(value, bool):
        _fail(field, 'expected an integer')
    try:
        value = int(value)
    except (TypeError, ValueError):
        _fail(field, 'expected an integer')
    if value < 0 or value > maximum:
        _fail(field, 'out of range')
    return value


def timestamp_field(data, field):
    value = data.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).isdigit() or len(str(value)) > 20:
        _fail(field, 'expected a unix timestamp')
    return value


def string_field(data, field, maximum, pattern=None):
    value = data.get(field)
    if not isinstance(value, str) or not value or len(value) > maximum or (pattern and not pattern.match(value)):
        _fail(field, 'malformed')
    return value


def id_list_field(data, field):
    value = data.get(field)
    if not isinstance(value, list) or len(value) > MAX_ID_LIST or not all(isinstance(v, str) and 0 < len(v) <= 100 for v in value):
        _fail(field, 'expected a list of ids')
    return value


def validate_pre_key(key):
    if not isinstance(key, dict):
        raise ValidationError({'pre_keys': 'expected objects'})
    int_field(key, 'id')
    base64_field(key, 'public', PUBLIC_KEY)
    base64_field(key, 'cipher', CIPHER)
    base64_field(key, 'salt', SALT)


def validate_signed_pre_key(key):
    validate_pre_key(key)
    base64_field(key, 'signature', SIGNATURE)
    timestamp_field(key, 'timestamp')


def validate_identity_key(key):
    validate_pre_key(key)
    timestamp_field(key, 'timestamp')


def validate_pre_keys_upload(data):
    pre_keys = data.get('pre_keys')
    if not isinstance(pre_keys, list) or not pre_keys or len(pre_keys) > MAX_LIST:
        _fail('pre_keys', 'expected a non-empty list')
    for key in pre_keys:
        validate_pre_key(key)
    int_field(data, 'next_pre_key_id')


def validate_pre_key_bundle_upload(data):
    for field in ('identity_key', 'signed_pre_key'):
        if not isinstance(data.get(field), dict):
            _fail(field, 'expected an object')
    validate_identity_key(data['identity_key'])
    validate_signed_pre_key(data['signed_pre_key'])
    validate_pre_keys_upload(data)
    string_field(data, 'password_salt', SALT)
    string_field(data, 'password_hash', 200)
    string_field(data, 'one_time_id', 100)
    string_field(data, 'device_id', 1000)
    string_field(data, 'device_name', 100)
    int_field(data, 'local_id', 2 ** 32 - 1)


def validate_sender_key(key, field='key'):
    if not isinstance(key, dict):
        raise ValidationError({field: 'expected an object'})
    int_field(key, 'pre_key_id')
    int_field(key, 'identity_key_id')
    string_field(key, 'key', MAX_SENDER_KEY)
    string_field(key, 'stick_id', 100, STICK_ID)


def validate_sender_key_upload(data):
    validate_sender_key(data)
    string_field(data, 'for_user', 100)


def validate_sender_keys_upload(data, uploader_id):
    users_id = id_list_field(data, 'users_id')
    keys = data.get('keys')
    if not isinstance(keys, dict):
        _fail('keys', 'expected an object keyed by user id')
    for user_id in users_id:
        key = keys.get(user_id)
        validate_sender_key(key, 'keys')
        if user_id != str(uploader_id):
            # Another member's key names its recipient; the uploader's own entry is their encryption sender key.
            string_field(key, 'for_user', 100)


def validate_standard_sender_keys_upload(data):
    string_field(data, 'stick_id', 100)
    keys = data.get('keys_to_upload')
    if not isinstance(keys, dict) or len(keys) > MAX_ID_LIST or not all(
            isinstance(k, str) and isinstance(v, str) and len(v) <= MAX_SENDER_KEY for k, v in keys.items()):
        _fail('keys_to_upload', 'expected an object of sender keys')
