#!/usr/bin/env bash
# Start a local LDAP on 127.0.0.1:3389 with test iButtons (see seed.ldif).
# Then: SNOEP_LDAP_CONFIG=dev/ldap/ldap.env python3 server/app.py
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
docker build -q -t snoep-ldap-dev . >/dev/null
docker rm -f snoep-ldap-dev >/dev/null 2>&1 || true
docker run -d --name snoep-ldap-dev -p 127.0.0.1:3389:389 snoep-ldap-dev >/dev/null
echo "LDAP dev on ldap://127.0.0.1:3389 (cn=admin,dc=bitlair,dc=nl / devpassword). Try:"
echo "  ldapsearch -H ldap://127.0.0.1:3389 -x -D cn=admin,dc=bitlair,dc=nl -w devpassword -b dc=bitlair,dc=nl '(iButtonID=33801c2a050000ba)'"
