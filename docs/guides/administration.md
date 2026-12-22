# Manage tenants, budgets and keys

This guide is for the person who decides who may use the engine and how much they may spend. Each task is one HTTP
request. None of them moves ETH: they change figures in a ledger, and the wallet pays only when a job runs.

You need a running engine that is [set up to pay](payments-setup.md), its address, and an admin key.

## Who may do what

| | What it is | What it may do |
| --- | --- | --- |
| **Clearinghouse admin** | The engine's own administrator. `lpb bootstrap-admin` made the first key | Everything, for every tenant. The only one who creates tenants and gives them money |
| **Tenant admin** | The administrator of one organization | Divide that tenant's budget among its users, and manage their keys |
| **Auditor** | A reader of one organization, for example a dashboard | Read that tenant's budget, users, usage and costs. Change nothing |
| **Actor** | One user, or one application | Run jobs, and read its own jobs and costs |

A **grant** is a tenant's budget. An **allocation** is one user's share of it. Taking the clearinghouse admin's key away
from daily work is worth the trouble: give each tenant's administrator a tenant admin key, which can never spend more
than that tenant's grant.

**If your engine uses a payment clearinghouse,** the grant is the clearinghouse operator's to raise, and allocations are
made by [a script or by your application](payments-setup.md#3-give-a-user-an-allocation), not by the routes here.
[Make one key first](#with-a-payment-clearinghouse-make-your-own-tenant-admin-key); then use the sections on
[keys](#manage-keys) and [costs](#see-what-was-spent).

## Before you start

The examples are for bash, and use these names. `secrets/admin.json` is the file that `lpb bootstrap-admin` wrote.

```sh
umask 077; set -C                 # new files hold keys: only you can read them, and none is replaced
ENGINE=http://127.0.0.1:8080
as() { curl -s -H "Authorization: Bearer $1" -H 'Content-Type: application/json' "${@:2}"; }
ADMIN=$(jq -r .token secrets/admin.json)
```

**About `operation_ref`.** Each command that gives money or makes a key carries a name you choose. If you are not sure
that a command arrived, **send exactly the same request again with the same name**: it is applied once, and the second
answer repeats the first. A new name is a new command, and tops up a second time. Good names say what and when:
`topup-acme-2026-12`.

### With a payment clearinghouse: make your own tenant admin key

There are two services, and **each accepts only the keys it issued itself.** The tenant admin key you were given is the
clearinghouse's: it is in your engine's settings, and your engine refuses it from a caller. For your own users, keys and
costs, make a tenant admin key at your engine:

```sh
TENANT=$(sed -n 's/^LPB_CLEARINGHOUSE_TENANT_ID=//p' engine.env)
as $ADMIN $ENGINE/v1/keys \
  -d '{"kind":"tenant_admin","actor_id":"our-admin","tenant_id":"'$TENANT'","operation_ref":"key-our-admin-1"}' > secrets/our-admin.json
ACME=$(jq -r .token secrets/our-admin.json)
```

With these names set, the commands on keys and costs work at your engine as they are printed. A command with
`clearinghouse` in its path is for the clearinghouse, and answers 404 at your engine.

## Manage a tenant

### Create one

```sh
as $ADMIN $ENGINE/v1/clearinghouse/tenants \
  -d '{"name":"Acme","amount":{"amount":"5","currency":"USD"},"operation_ref":"onboard-acme"}' > secrets/acme.json
TENANT=$(jq -r .tenant_id secrets/acme.json)
ACME=$(jq -r .admin_key.token secrets/acme.json)
```

The tenant has a grant of $5. `secrets/acme.json` holds its id and its first tenant admin key. **The key is shown once.**
Send it to the tenant's administrator over a channel you trust, then delete your copy.

If the answer was lost, the file is empty or holds an error:
[get the tenant's id back, and make another key](payments-setup.md#5-give-a-tenant-a-grant-and-a-user-an-allocation).

### See every tenant, and what each has left

```sh
as $ADMIN $ENGINE/v1/clearinghouse/tenants | jq '.[] | {name, status, total: .total.amount, unallocated: .unallocated.amount, spent: .spent.amount}'
```

| Field | Meaning |
| --- | --- |
| `total` | Everything granted so far, top-ups included |
| `unallocated` | What no user holds yet |
| `spent` | What the network has charged |
| `allocated_unspent` | What users hold and have not spent |

### Give it more

```sh
as $ADMIN $ENGINE/v1/clearinghouse/tenants/$TENANT/grant/top-up -w '%{http_code}\n' \
  -d '{"amount":{"amount":"2","currency":"USD"},"operation_ref":"topup-acme-2026-12"}'
```

It answers `204`, with no text. There is no command that lowers a grant.

**A grant is a promise that your wallet has to keep.** Before you raise one, compare the unspent grants with the
wallet's deposit: [Compare the wallet with what you have granted](#compare-the-wallet-with-what-you-have-granted).

### Pause it, and let it go on

```sh
as $ADMIN $ENGINE/v1/clearinghouse/tenants/$TENANT/status -d '{"status":"paused","operation_ref":"pause-acme-1"}' | jq
as $ADMIN $ENGINE/v1/clearinghouse/tenants/$TENANT/status -d '{"status":"active","operation_ref":"resume-acme-1"}' | jq
```

A paused tenant's users cannot pay for new jobs. Their keys still work for reading. A payment already signed is not
taken back. Use a new `operation_ref` each time: a repeated one answers with the old result and changes nothing.

## Manage a user's budget

The tenant's own administrator does this, with the tenant's admin key. The paths name no tenant, because the key says
which one it is.

### Give a user a budget, and add to it

```sh
as $ACME $ENGINE/v1/clearinghouse/actors/alice/allocation \
  -d '{"amount":{"amount":"1","currency":"USD"},"label":"Alice","operation_ref":"allot-alice"}' | jq '{actor_id, status}'
as $ACME $ENGINE/v1/clearinghouse/actors/alice/allocation/top-up \
  -d '{"amount":{"amount":"0.5","currency":"USD"},"operation_ref":"topup-alice-1"}' | jq '{actor_id, status}'
```

`alice` is the user's id in the engine: any text your application uses for them, or the `sub` of their token if they
[sign in through your identity provider](enterprise-sign-in.md). The money comes out of the tenant's grant. If too
little is left there, the answer is 409, `insufficient unallocated grant balance`.

**A user can spend a little more than they have.** The balance is checked before a payment and charged after it, so the
last job can take it below zero. Keep budgets small for users you do not know.

### See one user, or all of them

```sh
as $ACME $ENGINE/v1/clearinghouse/actors/alice/allocation | jq '.allowance | {status, granted: .granted.amount, spent: .spent.amount, available: .available.amount}'
as $ACME $ENGINE/v1/clearinghouse/actors | jq '.[] | {actor_id, label, allotted}'
```

`"allotted": false` marks a person who has signed in through your identity provider and has no budget yet.

### Replace a user's payment key

The engine pays for each user with a payment key that it keeps to itself. Replace it if you think it has leaked, or if
[the engine can no longer read it](operations.md#the-secret-key-is-lost). The budget stays the same:

```sh
as $ACME $ENGINE/v1/clearinghouse/actors/alice/allocation/rotate-payment-key \
  -d '{"operation_ref":"new-payment-key-alice-1"}' | jq '{actor_id, status}'
```

### Pause a user, or end their budget

```sh
as $ACME $ENGINE/v1/clearinghouse/actors/alice/allocation/status -d '{"status":"paused"}' | jq '{actor_id, status}'
as $ACME $ENGINE/v1/clearinghouse/actors/alice/allocation/status -d '{"status":"active"}' | jq '{actor_id, status}'
```

To end it for good:

```sh
as $ACME -X POST $ENGINE/v1/clearinghouse/actors/alice/allocation/revoke | jq '{actor_id, status}'
```

What the user had not spent goes back to the tenant's grant. **This does not take their access key away.** They can
still read their old jobs; [revoke the key](#revoke-a-key) as well if they should not.

## Manage keys

An access key says who is calling. It starts with `lpk_`, and the engine shows it once and keeps only a hash of it.
People who sign in through [your identity provider](enterprise-sign-in.md) need none.

### Give a user a key

```sh
as $ACME $ENGINE/v1/keys \
  -d '{"kind":"actor","actor_id":"alice","tenant_id":"'$TENANT'","label":"alice laptop","operation_ref":"key-alice-1"}' > secrets/alice.json
```

`tenant_id` must be the tenant's id. A key with another one cannot use the budget.

If the answer says `"token": null`, the key was made by an earlier request with the same `operation_ref`, and it cannot
be shown again. [Replace it](#replace-a-key).

### Give a dashboard a key that only reads

```sh
as $ACME $ENGINE/v1/keys \
  -d '{"kind":"auditor","actor_id":"dashboard","tenant_id":"'$TENANT'","operation_ref":"key-dashboard-1"}' > secrets/dashboard.json
```

It reads that tenant's jobs and costs at your engine. With your own Batteries it reads the tenant's budget and usage there
too. With a payment clearinghouse those are at the clearinghouse, which issues a key of its own for them, to the tenant
admin key it gave you: `POST /v1/clearinghouse/keys` at the clearinghouse's address, with the same body and no
`tenant_id`.

### Give another person an admin key

Only a clearinghouse admin can. For another administrator of one tenant (with a payment clearinghouse, use
[the command above](#with-a-payment-clearinghouse-make-your-own-tenant-admin-key) with another name):

```sh
as $ADMIN $ENGINE/v1/clearinghouse/tenants/$TENANT/keys \
  -d '{"kind":"tenant_admin","actor_id":"acme-second-admin","operation_ref":"key-acme-admin-2"}' > secrets/acme-2.json
```

For another administrator of the whole engine:

```sh
as $ADMIN $ENGINE/v1/keys \
  -d '{"kind":"clearinghouse_admin","actor_id":"second-operator","tenant_id":"default","operation_ref":"key-operator-2"}' > secrets/admin-2.json
```

**Do the second one on the first day.** If the only such key is lost, nobody can make another. An engine that runs only
a clearinghouse has no route for it, so keep two copies of its first key.

### Find a key

```sh
as $ADMIN "$ENGINE/v1/keys?tenant_id=$TENANT" | jq '.[] | {key_id, kind, actor_id, label, revoked_at}'
KEY=$(as $ADMIN "$ENGINE/v1/keys?tenant_id=$TENANT" | jq -r '.[] | select(.actor_id == "alice" and .revoked_at == null) | .key_id')
```

### Replace a key

```sh
as $ACME $ENGINE/v1/keys/$KEY/rotate -d '{"operation_ref":"rotate-alice-1"}' > secrets/alice-2.json
```

**The old key stops at once.** There is no time in which both work, so tell the user first.

### Revoke a key

```sh
KEY=$(jq -r .key.key_id secrets/alice-2.json)
as $ACME -X POST $ENGINE/v1/keys/$KEY/revoke -w '%{http_code}\n'
```

It answers `204`, and the key is refused from then on. A job that is running is not stopped. To stop a person
completely, revoke their key **and** pause or end their budget.

The log records each of these changes, with who made it: `keys.issued`, `keys.rotated` and `keys.revoked`.

## See what was spent

These figures are what the **network** charged. What you charge your own customers is your application's business.

**One tenant, by app and by how certain each figure is:**

```sh
as $ACME "$ENGINE/v1/costs/summary?start=2026-12-01T00:00:00Z" | jq '{start, end, jobs_with_cost, jobs_pending, by_class, by_app}'
```

It counts the jobs that were created between `start` and `end`. Without them, it covers the last 30 days. Add
`&actor_id=alice` for one user.

| Class | The network charged for | Charge your customer? |
| --- | --- | --- |
| `delivered` | A job whose result arrived | Yes |
| `failed_after_payment` | A job that failed after it was paid for | No. It is a cost of your own |
| `uncertain` | A job whose end nobody knows | Not yet. [Look at it first](operations.md#a-job-is-uncertain) |
| `pending` | A job whose charge is not final | Wait. It is not zero |

**One user's remaining budget** is in [their allocation](#see-one-user-or-all-of-them). The user reads the same figures
at `GET /v1/allowance`, with their own key.

**Every payment record of a tenant,** for your own accounting, is at `GET /v1/clearinghouse/usage`, in pages.

### Check that the books balance

For each user, what the payment service says was spent should equal what the engine's jobs cost:

```sh
as $ADMIN -X POST $ENGINE/v1/costs/sync | jq
as $ADMIN "$ENGINE/v1/costs/reconciliation?tenant_id=$TENANT&actor_id=alice" \
  | jq '{balanced, provider_spent, by_class, unattributed, pending_too_long_count}'
```

- **`"balanced": true`** is what you want.
- **`"balanced": false`** just after a job usually means that its charge is still on its way. Wait a few minutes, and send both requests again.
- **`unattributed` above zero** is a charge the engine cannot match to a job, for example of a job run after the backup
  you restored.
- **`"provider_spent": null`** means that the payment service could not be read.

If it stays unbalanced, whoever runs the engine should
[check the costs](operations.md#the-books-do-not-balance).

### Compare the wallet with what you have granted

This needs the clearinghouse admin's key and an engine that holds the wallet's side:

```sh
as $ADMIN $ENGINE/v1/clearinghouse/wallet | jq '{signer: .signer.ready, escrow, unspent_grants}'
```

`escrow` has the wallet's deposit and reserve in ETH; `unspent_grants` is what the tenants may still spend, in USD.
**Keep the deposit worth more than the unspent grants.** Nothing enforces it: when the deposit runs out, every tenant's
jobs are refused, whatever their grants say. `"signer": true` means only that the signer answers. It is `true` with an
empty wallet.

The self-hosted Compose project does not report the deposit, so `escrow` is empty there. Read it with
[the wallet tool](payments-setup.md#3-fund-the-wallet) instead.

## When the engine has two addresses

With `LPB_HTTP_PRIVATE_PORT` set, and always in an engine that runs only a clearinghouse, the engine has a public and a
private address:

| Key | Use it at |
| --- | --- |
| A clearinghouse admin's | The private address only. The public one answers 403 |
| Everyone else's | The public address only. The private one answers 403 |

The private address is on `127.0.0.1` unless you change it. Reach it from the engine's host, or through a tunnel.

## When a request is refused

| Answer | Cause, and what to do |
| --- | --- |
| 401 | The key is wrong or revoked, or the file it came from holds `"token": null` |
| 403, `a path that names a tenant is a clearinghouse admin's` | You used a tenant's key on a path with a tenant id. Use the path without it, for example `/v1/clearinghouse/grant` |
| 403, `a clearinghouse admin has no tenant of its own` | The reverse. Name the tenant, for example `/v1/clearinghouse/tenants/{tenant_id}/grant` |
| 403, `a tenant admin does not issue, rotate or revoke a tenant_admin key` | Ask the clearinghouse admin |
| 409, `insufficient unallocated grant balance` | The tenant's grant has too little left. Top it up, or give the user less |
| 409, `operation_conflict` | This `operation_ref` was used for a different request. Choose another name |
| 409, `operation_in_progress` | The first request has not finished. Wait as long as `Retry-After` says, then send the same request again |
| 502 or 503 | The payment service gave no usable answer, and the command may have been applied. **Send the same request again with the same `operation_ref`,** after two minutes. Do not choose a new one |
| 404 on every clearinghouse path | This engine uses a clearinghouse and has none of these routes, or you are at the other of its [two addresses](#when-the-engine-has-two-addresses) |

## How this guide was checked

On 22 December 2026, on Linux, with a build of the code this page came with, self-hosted payments and SQLite:

- **Run as written:** every command, in the order of the page except that a user's budget was ended before their payment
  key was replaced, which answers 404; the replacement was run on its own. A second clearinghouse admin key was also
  used to revoke the first.
- **Run on an engine that uses a payment clearinghouse,** with no clearinghouse behind it: the tenant admin key, every
  command on keys, and the cost summary.
- **Not run from this page:** a payment, so every amount spent was zero; and an engine with two addresses, which the
  tests cover.
