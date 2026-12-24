# Roadmap

Where Vouch is going, at a high level. Nothing here is a promise: there are no
dates, and the order and the details can change.

## Today

You approve an agent's sign-ins from your phone: once, always, or not at all.
The broker types the login into the agent's own browser and never hands the
password to the agent. Tools you trust can also ask your phone a yes or no
question. See the [README](README.md).

## The idea behind what comes next

**Govern who may act, and for how long, not every single endpoint.** Approving
API calls rule by rule is precise, but it is a lot of work to set up and look
after. It should be enough to say "this agent may do this kind of work, for
this long", and to have one place to say it: your phone.

Two more principles:

- **Any system.** A new system, at home or in the cloud, is added by describing
  it, not by changing Vouch's code.
- **Requests you can understand.** Each one is a single plain action and its
  impact, such as "Vouch is asking for approval to delete this entry", never a
  long shell command.

## Planned, in this order

1. **Agent permission prompts on your phone** (being investigated). When an
   agent would stop and ask for permission in its terminal, the question goes
   to Vouch, and your answer goes back to the agent. We are still checking
   how well this can work.
2. **Roles.** A role holds the key for one system, and an agent asks to act as
   that role. The agent never gets the key. Each role has two permissions, read
   and write, so you can leave reading on and approve writing. Adding a role
   should be one short form, with no users or permissions to set up by hand.
3. **Approving by voice** (being explored). For when you are driving or can't
   use the phone's screen: Vouch calls you, reads out who is asking and what
   for, and takes your answer. High-risk requests would still need the app.
4. **Approving `sudo`.** When an agent wants to run a command as another user
   or as root, your phone says in plain words what will happen, and you decide.
   A request that can't be explained simply is refused. No answer means no.
5. **A risk board for each role.** The endpoints of an API are sorted for you
   from low to high risk. You drag the ones you disagree with and approve the
   result. Each level has one rule, such as "just run" or "always ask".
   Anything new counts as high risk until you move it.

## API approvals

Approvals for individual API calls were built on the `api-approvals` branch and
have not been released. That work is being reworked in the direction above.

## Have a say

Open an issue if one of these matters to you, or if something is missing.
Report anything security related privately, as [SECURITY.md](SECURITY.md)
describes.
