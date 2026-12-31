---
title: REST API to control your Modoboa instance.
description: Guide to describe the use of the REST API to manage your modoboa instance
head:
  - - meta
    - name: 'keywords'
      content: 'modoboa, rest api, swagger, authorization, token' 
---

# REST API

To ease the integration with external sources (software or other), Modoboa provides a REST API.

Every installed instance comes with a ready-to-use API and a documentation.

**You will find them using the following url patterns:**

- New API+Docs: *https://\<hostname\>/api/schema-v2/swagger/*
- Old API (deprecated): *https://\<hostname\>/api/v1/*

::: warning
The API v1 is deprecated since Modoboa 2.15.0 and will be removed in
Modoboa 3.0. Use the API v2 for new integrations, and
[migrate existing ones](#migrate-from-the-api-v1).
:::

::: warning
You need to be logged in for the API docs to show.
:::

**Examples:**

* [Demo Instance](https://demo.modoboa.org/api/schema-v2/swagger/ "Demo Instance Swagger API")

documentation is available on the official demo.

Using this API requires an authentication and for now, only a token
based authentication is supported. To get a valid token, log-in to your
instance with a super administrator, go to `Settings > API` and
activate the API access. Press the Update button and wait until the page
is reloaded, the token will be displayed.

![image](/api_access_form.png){.align-center}

To make valid API calls, every requests you send must embed this token
within an Authorization HTTP header like this:

    Authorization: Token <YOUR_TOKEN>

and the content type of those requests must be `application/json`.

## Migrate from the API v1

Responses of the API v1 carry a `Deprecation` HTTP header. Its use is also
recorded in the audit trail, once a day per user, with the client address and
user agent, so you can find the integrations left to migrate.

The same token works with both versions. Replace `/api/v1/` by `/api/v2/` in
your URLs, then check these differences:

| API v1 | API v2 |
| --- | --- |
| `GET /domains/`, `/accounts/` and `/aliases/` return a list | Paginated: read the `results` key, and use the `page` and `page_size` parameters (50 items per page by default) |
| `DELETE /domains/{id}/` | `POST /domains/{id}/delete/` |
| `GET /accounts/?domain=<name>` | `GET /accounts/?domain=<id>` |
| `random_password` field when creating an account | Call `GET /accounts/random_password/` and send the result as `password` |
| `domains` field of accounts | Ignored on update, and on creation too if per-administrator limits are enabled: use `POST /domains/{id}/administrators/add/` and `/administrators/remove/` with `{"account": <id>}` |
| `mailbox.full_address` field when creating or updating an account | Ignored: the address of the mailbox is the `username` of the account, which must be an email address if there is a mailbox |
| Creating or updating an account returns the whole `mailbox` | `full_address` and the usage fields are missing: read them with `GET /accounts/{id}/` |
| `POST /domains/` accepts the `relaydomain` type alone | The `transport` field is required for this type |
| `internal` field of aliases | Removed |

The `domainaliases`, `senderaddresses`, `resources` and `relaydomains`
endpoints are the same in both versions.

<OAInfo />

<OAServers />
