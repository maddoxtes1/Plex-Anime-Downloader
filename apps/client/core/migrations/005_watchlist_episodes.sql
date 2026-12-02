-- Popup « Ajouter » : une sélection d'épisodes d'une œuvre (liste JSON de numéros ; NULL = tous).
ALTER TABLE watchlist ADD COLUMN episodes TEXT;
ALTER TABLE requests ADD COLUMN episodes TEXT;
