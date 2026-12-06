# Skill : Samsung Health

> **Description** : lit un instantané local du sommeil Samsung Health pour le bilan matinal. S'applique uniquement quand la source santé effective est `samsung_health`.

## Quand il s'applique

Opt-in strict. La source santé (`[health].source`) se résout séparément de la source d'activités
(`[data].source`) : les activités, calendriers et envois de séances continuent de suivre `[data].source`.
Avec `[health].source = "primary"` (défaut), ce skill n'est jamais chargé.

Mise en place de la source locale : [Samsung Health (sommeil)](../samsung-health.md).

## Comportement selon `[health].morning_check`

| Niveau | Effet |
|---|---|
| `off` | Aucun bilan : rien n'est lu, rien n'est écrit. |
| `minimal` | Une ligne : « préparation Samsung Health indisponible ». Aucune lecture du sommeil, aucune décision d'entraînement tirée de la santé. |
| `full` | Une lecture du sommeil du jour de réveil (`scripts/arc_samsung_health.py health-day`, lecture seule), réutilisée si déjà disponible dans la session. |

## Ce que le bilan contient, et ce qu'il ne contient pas

- Durée et disponibilité du sommeil observées. La fraîcheur et l'exhaustivité d'un instantané manuel sont inconnues.
- **Indisponibles** : VFC, FC de repos, readiness et score de sommeil. L'instantané seul n'établit ni récupération, ni dette de sommeil, ni préparation.
- Aucune lecture santé du fournisseur principal (poids, cycle, body battery) : une seule source santé par jour.
- Le fichier `medical/AAAA-MM-JJ_health.md` n'est jamais écrasé s'il porte déjà les mesures d'un autre fournisseur ; le conflit est signalé localement.

## Confidentialité

La synchronisation automatique n'envoie jamais de valeurs de sommeil dans les notifications (ntfy, Telegram) :
elles disent seulement que la synchronisation est terminée.
