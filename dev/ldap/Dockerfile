# Local LDAP for developing iButton payments: OpenLDAP with an ibuttonHolder
# schema like Bitlair's (iButtonID, revbank) and a few test iButtons.
FROM debian:bookworm-slim
RUN echo 'slapd slapd/no_configuration boolean true' | debconf-set-selections \
    && apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends slapd ldap-utils \
    && rm -rf /var/lib/apt/lists/*
COPY bitlair.schema /etc/ldap/schema/bitlair.schema
COPY slapd.conf /etc/ldap/slapd.conf
COPY seed.ldif /seed.ldif
RUN mkdir -p /var/lib/ldap /run/slapd && slapadd -f /etc/ldap/slapd.conf -l /seed.ldif \
    && chown -R openldap:openldap /var/lib/ldap /run/slapd
EXPOSE 389
CMD ["slapd", "-d", "0", "-u", "openldap", "-g", "openldap", "-f", "/etc/ldap/slapd.conf", "-h", "ldap:///"]
