---
title: manual step to made modoboa installation
description: This guide describe all steps to install modoboa
head:
  - - meta
    - name: 'keywords'
      content: 'modoboa, installation, postfix, dovecot, rspamd, opendkim, amavis, radicale, nginx'
---

# Manual installation

For those who need a manual installation or who just want to setup a specific part, 

here are the steps you must follow:

* [Modoboa](modoboa) 
* [Web Server](webserver)
* [Dovecot](dovecot) 
* [Postfix](postfix)
* [Rspamd](rspamd) for filtering and DKIM signing. If you choose Rspamd, skip OpenDKIM and Amavis.
* [OpenDKIM](opendkim) for signing without Rspamd
* [Radicale](radicale)
* [Amavis](amavis) for filtering without Rspamd
