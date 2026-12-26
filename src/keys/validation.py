"""
Shape checks for the key endpoints (audit S7). Everything the client uploads as key material is base64 of a known
byte length and ids are small non-negative integers; a request that does not match is answered 400 before anything
is stored. The checks accept the request as the handlers send it (snake-cased bodies) and are deliberately literal:
they refuse shapes the clients never produce, they do not interpret the material.
"""
import base64
import binascii
import re

from rest_framework.exceptions import ValidationError
from stick_protocol.stick_protocol import key_cipher_format, is_key_salt

BASE64 = re.compile(r'[A-Za-z0-9+/]+={0,2}\Z')
DIGITS = re.compile(r'[0-9]{1,10}\Z')
TIMESTAMP = re.compile(r'[0-9]{1,20}\Z')
# Byte sizes the clients produce (Android `pbEncrypt`, iOS `pbEncrypt`): a Curve25519 public key with its type
# byte, an Ed25519-style signature, a 32-byte salt (per key in backup format v1, the account's backup salt in v2).
# A key cipher is 64 bytes in format v1 (IV and the padded private key) or 62 in v2 (marker, parameter set, nonce,
# sealed key and tag); the server library tells them apart (`key_cipher_format`, KEY_BACKUP.md) and this module
# accepts exactly what it accepts. The password salt is 32 random bytes as well.
PUBLIC_KEY = 33
SIGNATURE = 64
SALT = 32
MAX_PASSWORD_HASH = 200
# Vault ciphers the password change re-encrypts: opaque to the server, bounded by their columns.
MAX_VAULT_CIPHER = 1000
MAX_NOTE_CIPHER = 3000
MAX_VAULT_LIST = 50000
# A re-encryption (password change, format upgrade) must cover every stored key, and the number of PreKeys an
# account holds is not bounded by any one upload (used ones stay until the retention job removes them).
MAX_REENCRYPT_LIST = 100000
MAX_KEY_ID = 2 ** 31 - 1
STICK_ID = re.compile(r'[0-9a-fA-F-]{36}[0-9]{1,9}\Z')
MAX_SENDER_KEY = 500
# Keys uploaded in one request. Prekey refills are a few dozen; registration uploads ten.
MAX_LIST = 500
# Targets of one bundle or sender-key request. A profile share reaches every connection of the caller at once, so
# this is bounded by the largest connection list the app allows, not by a typical request.
MAX_ID_LIST = 5000


def _fail(field, why):
    raise ValidationError({field: why})


def object_body(data, field='body'):
    # A JSON array or scalar body reaches the view as a list or a string; refuse it before any `.get`.
    if not isinstance(data, dict):
        _fail(field, 'expected an object')
    return data


def base64_field(data, field, size):
    value = object_body(data).get(field)
    if isinstance(value, str) and BASE64.match(value):
        try:
            if len(base64.b64decode(value, validate=True)) == size:
                return value
        except (binascii.Error, ValueError):
            pass
    _fail(field, 'expected base64 of %d bytes' % size)


def key_cipher_field(data, field='cipher'):
    """A private-key cipher in backup format v1 or v2, as the server library defines them."""
    value = object_body(data).get(field)
    if isinstance(value, str) and BASE64.match(value) and key_cipher_format(value)[0] is not None:
        return value
    _fail(field, 'expected a key cipher in backup format v1 or v2')


def key_salt_field(data, field='salt'):
    value = object_body(data).get(field)
    if isinstance(value, str) and BASE64.match(value) and is_key_salt(value):
        return value
    _fail(field, 'expected base64 of %d bytes' % SALT)


def _int(value, field, maximum):
    if isinstance(value, bool) or not (isinstance(value, int) or (isinstance(value, str) and DIGITS.match(value))):
        _fail(field, 'expected an integer')
    value = int(value)
    if value < 0 or value > maximum:
        _fail(field, 'out of range')
    return value


def int_field(data, field, maximum=MAX_KEY_ID):
    return _int(object_body(data).get(field), field, maximum)


def optional_int_field(data, field, maximum=MAX_KEY_ID):
    """An integer that may be absent or null (a bundle served from an exhausted PreKey pool has no `pre_key_id`)."""
    value = object_body(data).get(field)
    return None if value is None else _int(value, field, maximum)


def timestamp_field(data, field):
    value = object_body(data).get(field)
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not TIMESTAMP.match(str(value)):
        _fail(field, 'expected a unix timestamp')
    return value


def string_field(data, field, maximum, pattern=None):
    value = object_body(data).get(field)
    if not isinstance(value, str) or not value or len(value) > maximum or (pattern and not pattern.match(value)):
        _fail(field, 'malformed')
    return value


def id_list_field(data, field):
    value = object_body(data).get(field)
    if not isinstance(value, list) or len(value) > MAX_ID_LIST or not all(isinstance(v, str) and 0 < len(v) <= 100 for v in value):
        _fail(field, 'expected a list of ids')
    return value


def validate_pre_key(key):
    object_body(key, 'pre_keys')
    int_field(key, 'id')
    base64_field(key, 'public', PUBLIC_KEY)
    key_cipher_field(key)
    key_salt_field(key)


def validate_signed_pre_key(key, field='signed_pre_key'):
    object_body(key, field)
    validate_pre_key(key)
    base64_field(key, 'signature', SIGNATURE)
    timestamp_field(key, 'timestamp')


def validate_identity_key(key):
    """
    An identity key upload. Since server library 1.4.0 it may embed `signed_pre_key` (activated together with the
    identity key) and chain itself to the key it replaces with `prev_key_id` and `signature`, both or neither
    (IDENTITY_CHAIN.md). The library checks the chain pair again; this refuses the malformed shapes first.
    """
    validate_pre_key(key)
    timestamp_field(key, 'timestamp')
    if key.get('signed_pre_key') is not None:
        validate_signed_pre_key(key['signed_pre_key'])
    chained = key.get('prev_key_id') is not None or key.get('signature') is not None
    if chained:
        int_field(key, 'prev_key_id')
        base64_field(key, 'signature', SIGNATURE)


def validate_pre_keys_upload(data):
    pre_keys = object_body(data).get('pre_keys')
    if not isinstance(pre_keys, list) or not pre_keys or len(pre_keys) > MAX_LIST:
        _fail('pre_keys', 'expected a non-empty list')
    for key in pre_keys:
        validate_pre_key(key)
    int_field(data, 'next_pre_key_id')


def validate_pre_key_bundle_upload(data):
    object_body(data)
    for field in ('identity_key', 'signed_pre_key'):
        object_body(data.get(field), field)
    validate_identity_key(data['identity_key'])
    validate_signed_pre_key(data['signed_pre_key'])
    validate_pre_keys_upload(data)
    base64_field(data, 'password_salt', SALT)
    string_field(data, 'password_hash', 200)
    string_field(data, 'one_time_id', 100)
    string_field(data, 'device_id', 1000)
    string_field(data, 'device_name', 100)
    int_field(data, 'local_id')  # User.local_id is a signed 32-bit column


def validate_sender_key(key, field='key'):
    object_body(key, field)
    optional_int_field(key, 'pre_key_id')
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
            # Another member's key names its recipient.
            string_field(key, 'for_user', 100)
        else:
            # The uploader's own entry is their encryption sender key, stored under its own key id.
            int_field(key, 'id')


def validate_standard_sender_keys_upload(data):
    """
    `keys_to_upload` maps a recipient one-time id to the sealed sender key: a string (clients before 1.4.0), or an
    object `{key, identity_key_id | identity_key_public, for_user?}` naming the recipient's identity key the
    pairwise session was built against (server library 1.4.0).
    """
    string_field(data, 'stick_id', 100)
    keys = data.get('keys_to_upload')
    if not isinstance(keys, dict) or len(keys) > MAX_ID_LIST or not all(isinstance(k, str) and 0 < len(k) <= 100 for k in keys):
        _fail('keys_to_upload', 'expected an object of sender keys')
    for value in keys.values():
        if isinstance(value, str):
            if not 0 < len(value) <= MAX_SENDER_KEY:
                _fail('keys_to_upload', 'expected an object of sender keys')
            continue
        object_body(value, 'keys_to_upload')
        string_field(value, 'key', MAX_SENDER_KEY)
        if value.get('for_user') is not None:
            string_field(value, 'for_user', 100)
        if value.get('identity_key_id') is None and value.get('identity_key_public') is None:
            _fail('keys_to_upload', 'identity_key_id or identity_key_public expected')
        if value.get('identity_key_id') is not None:
            int_field(value, 'identity_key_id')
        if value.get('identity_key_public') is not None:
            base64_field(value, 'identity_key_public', PUBLIC_KEY)


def _reencrypted_key_set(data):
    """The three key lists of a re-encryption: every entry an id, a cipher in a known format and a 32-byte salt."""
    object_body(data, 'keys')
    string_field(data, 'current_pass', MAX_PASSWORD_HASH)
    for group in ('pre_keys', 'signed_pre_keys', 'identity_keys'):
        keys = data.get(group)
        if not isinstance(keys, list) or len(keys) > MAX_REENCRYPT_LIST:
            _fail(group, 'expected a list')
        for key in keys:
            object_body(key, group)
            int_field(key, 'id')
            key_cipher_field(key)
            key_salt_field(key)


def _opaque_cipher(data, field, maximum):
    """
    A Vault cipher as the app re-encrypts it: a string bounded by its column, or null. The engine itself sends
    null for a file whose cipher column is empty (`FetchAllVaultCipher`), and the iOS module passes it back
    unchanged, so null is a shape the app in the stores produces; an empty string is a stored value too.
    """
    value = object_body(data).get(field)
    if value is not None and not (isinstance(value, str) and len(value) <= maximum):
        _fail(field, 'malformed')
    return value


def _vault_cipher_list(data, field, id_field='id', maximum=MAX_VAULT_CIPHER, extra=()):
    entries = object_body(data, 'vault_cipher').get(field)
    if not isinstance(entries, list) or len(entries) > MAX_VAULT_LIST:
        _fail(field, 'expected a list')
    for entry in entries:
        object_body(entry, field)
        _int(entry.get(id_field), field, 2 ** 63 - 1)  # File and VaultNote ids are integer columns
        _opaque_cipher(entry, 'cipher', maximum)
        for name in extra:
            _opaque_cipher(entry, name, maximum)


def validate_change_password(data):
    """
    The password change: `keys` (the current password hash, the new one, its salt and the full re-encrypted key
    set), `vault_cipher` (the re-encrypted Vault files, notes and profile picture) and `device_id`. Shapes only;
    the library decides completeness, format consistency and the password itself.
    """
    object_body(data)
    keys = object_body(data.get('keys'), 'keys')
    _reencrypted_key_set(keys)
    string_field(keys, 'new_pass', MAX_PASSWORD_HASH)
    base64_field(keys, 'new_salt', SALT)
    vault = object_body(data.get('vault_cipher'), 'vault_cipher')
    _vault_cipher_list(vault, 'files_cipher', extra=('preview_cipher',))
    _vault_cipher_list(vault, 'notes_cipher', maximum=MAX_NOTE_CIPHER)
    profile = object_body(vault.get('profile'), 'profile')
    _opaque_cipher(profile, 'profile_picture_cipher', MAX_VAULT_CIPHER)
    string_field(data, 'device_id', 1000)


def validate_key_bundle_request(data):
    """The caller's own key bundle against the password: the login password hash."""
    object_body(data)
    string_field(data, 'password_hash', MAX_PASSWORD_HASH)


def validate_upgrade_key_ciphers(data):
    """The move of an account's key ciphers to backup format v2: the current password hash and the full key set."""
    _reencrypted_key_set(object_body(data))


def validate_identity_key_chain_request(params):
    """
    Query parameters of the chain fetch: the user, optionally the key the chain should end at, and optionally the
    session the request is for (`stick_id` or `stickId`, as the bundle fetches take it), for the authorisation rule.
    """
    user_id = params.get('id')
    if not isinstance(user_id, str) or not 0 < len(user_id) <= 100:
        _fail('id', 'expected a user id')
    key_id = params.get('key_id')
    stick_id = params.get('stick_id', params.get('stickId'))
    if stick_id is not None and not (isinstance(stick_id, str) and len(stick_id) <= 100):
        _fail('stick_id', 'malformed')
    return user_id, None if key_id in (None, '') else _int(key_id, 'key_id', MAX_KEY_ID), stick_id or None
