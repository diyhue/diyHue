import ssl


class LazyHandshakeContext(ssl.SSLContext):
    """Server context whose connections do the TLS handshake on first use.

    A listening socket wrapped with the default settings does the handshake
    inside accept(), which the web server calls from its only accepting
    thread: one client that connects and then goes quiet keeps every other
    client out. Without it accept() returns at once and the handshake runs
    on the first read, in the thread that serves that connection.
    """

    def wrap_socket(self, sock, *args, **kwargs):
        kwargs["do_handshake_on_connect"] = False
        return super().wrap_socket(sock, *args, **kwargs)


def httpsContext(certFile):
    """TLS context of the HTTPS API, with the certificate chain of certFile."""
    ctx = LazyHandshakeContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=certFile)
    ctx.options |= ssl.OP_CIPHER_SERVER_PREFERENCE
    ctx.set_ciphers('ECDHE-ECDSA-AES128-GCM-SHA256')
    ctx.set_ecdh_curve('prime256v1')
    return ctx
