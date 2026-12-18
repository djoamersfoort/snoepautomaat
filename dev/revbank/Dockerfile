# Local RevBank for developing the payment integration, reached over ssh like
# bank.bitlair.nl: the "bank" user goes straight into RevBank.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
      perl libterm-readline-gnu-perl libcurses-ui-perl libjson-perl \
      openssh-server git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
# Pinned upstream RevBank (https://github.com/revspace/revbank)
ARG REVBANK_REF=78149ed
RUN git clone -q https://github.com/revspace/revbank.git /opt/revbank \
    && git -C /opt/revbank checkout -q "$REVBANK_REF"
# Like bank.bitlair.nl: more than 30 completions -> "(N candidates; type more ...)"
COPY bitlair-completion.pl /tmp/bitlair-completion.pl
RUN perl -0pi /tmp/bitlair-completion.pl /opt/revbank/lib/RevBank/Prompt.pm
RUN useradd -m -s /bin/sh bank && mkdir -p /run/sshd
COPY revbank-shell /usr/local/bin/revbank-shell
COPY sshd/revbank.conf /etc/ssh/sshd_config.d/revbank.conf
COPY data/ /seed/
COPY entrypoint.sh /entrypoint.sh
RUN chmod 755 /usr/local/bin/revbank-shell /entrypoint.sh
EXPOSE 22
ENTRYPOINT ["/entrypoint.sh"]
