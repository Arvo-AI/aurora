"""What the OCI connect form is told when an input cannot be used.

No message interpolates key material or a passphrase. A response is built from
``OciInputError.message``, not ``str(error)``: code scanning reads any text
taken from a caught exception as a leaked stack trace.
"""

_PEM_HEADERS = "-----BEGIN PRIVATE KEY----- (or BEGIN RSA PRIVATE KEY)"

MESSAGES = {
    # Private key
    "empty": "Paste the private key of your OCI API signing key.",
    "too_large": "That file is too large to be an OCI API signing key. Upload the private key PEM file.",
    "public_key": (
        "That is a public key. Upload the private key file instead (usually named "
        "oci_api_key.pem, not oci_api_key_public.pem)."
    ),
    "certificate": "That is a certificate, not a private key. Upload the private key PEM file.",
    "openssh_format": (
        "That key is in OpenSSH format. OCI API keys must be PEM. Convert it with "
        "`ssh-keygen -p -m PEM -f <file>` or generate an API key in the OCI console."
    ),
    "putty_format": (
        "That is a PuTTY (.ppk) key. Export it as an OpenSSL/PEM private key "
        "(PuTTYgen: Conversions > Export OpenSSH key) and upload that."
    ),
    "binary_or_pkcs12": (
        f"That file is binary (DER or PKCS#12). Upload the PEM private key, which starts with {_PEM_HEADERS}."
    ),
    "not_pem": f"No PEM private key was found. The key should start with {_PEM_HEADERS}.",
    "encrypted_no_passphrase": "This private key is encrypted. Enter its passphrase.",
    "wrong_passphrase": "The passphrase does not decrypt this private key.",
    "kdf_too_costly": (
        "This key's encryption asks for more work to unlock than Aurora accepts. Remove the "
        "passphrase with `openssl pkey -in <file> -out <new file>` and upload the new file."
    ),
    "unsupported_key_type": "OCI API signing keys must be RSA keys. This key is not RSA.",
    "key_too_small": "OCI API signing keys must be RSA keys of at least 2048 bits.",
    "unparseable": "The private key could not be read. Check that the whole PEM file was pasted.",
    "multiple_private_keys": (
        "The file contains more than one private key. Upload only the key registered with OCI."
    ),
    # OCIDs, region, fingerprint
    "missing": "{label} is required.",
    "ocid_malformed": "{label} is not a valid OCID. It should look like ocid1.{expected}.oc1..aaaa…",
    "ocid_legacy_format": (
        "{label} uses the legacy ocidv1: format. Copy the current OCID (starting with ocid1.) "
        "from the OCI console."
    ),
    "ocid_wrong_type": (
        "You pasted a {pasted} OCID into {label}, which expects a {expected} OCID: one that "
        "starts with ocid1.{expected}"
    ),
    "ocids_swapped": "The tenancy and user OCIDs look swapped. Put each in the other field.",
    "realm_mismatch": (
        "{label} belongs to realm {realm}, but the tenancy is in realm {tenancy_realm}. "
        "Use OCIDs from the same tenancy."
    ),
    "region_invalid": "Region is not a valid OCI region identifier. Use the identifier, for example us-ashburn-1.",
    "region_key_not_identifier": (
        "'{value}' is a region key. Use the region identifier instead, for example us-ashburn-1."
    ),
    "unsupported_realm": "OCI realm {realm} is not supported.",
    "invalid_fingerprint": (
        "The fingerprint should be 16 pairs of hex digits separated by colons, "
        "for example 12:34:56:78:9a:bc:de:f0:12:34:56:78:9a:bc:de:f0."
    ),
    "fingerprint_mismatch": (
        "The fingerprint you entered does not match this private key, whose fingerprint is {actual}. "
        "Check that you chose the key you added for this user, or leave the fingerprint empty."
    ),
}


class OciInputError(ValueError):
    """A connect input that cannot be used. ``message`` is safe to show to the user."""

    def __init__(self, code: str, **values):
        self.code = code
        self.message = MESSAGES[code].format(**values)
        super().__init__(self.message)
