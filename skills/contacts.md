# Contacts Skill Playbook
- Always resolve a person's name or alias with `contacts_lookup` before calling or messaging.
- Use `contacts_add_or_update` to save or update phone numbers, emails, aliases, and WhatsApp IDs.
- Phone numbers default to Indian `+91` E.164 normalization for 10-digit or leading-`0` inputs.
- Use `contacts_import_csv` for bulk CSV imports and `contacts_sync_phone` for Android ADB sync.
