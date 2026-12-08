# ADR: Link Discord and Google sign-ins to one browser profile

**Status:** accepted 2026-12-08 as built
**Date:** 2026-12-05
**Amends:** [ADR 0046](0046-browser-chat-profiles.md)

## Context and problem statement

Browser chat approves Discord accounts by user ID. Add Google approval by verified email,
admit either account when verified emails match, and let testers link both accounts.

## Considered options

1. Admit matching verified emails and require proof of both accounts before they share a profile.
2. Link accounts automatically on a matching email.
3. Extend the central Authenticator. Its current Discord flow uses a provider-specific
   account and it has no Google sign-in or account linking.

## Decision outcome

Exchange both providers' codes on the backend. Retain separate allowlists for Discord IDs
and Google emails. An approved Discord account associates its verified email with its ID
on sign-in. Either approval can admit the other provider with a matching verified email.

To share a profile, start linking from its authenticated session and verify the other
account. Both provider IDs then point to that profile, including when their emails differ.
Keep the provider IDs bound after revocation so a reassigned address cannot claim the profile.

## Consequences

The site starts with fresh profiles. After linking, both sign-in methods open the profile
where the tester started linking.

## Related

- [Browser chat setup](../web-chat.md)
