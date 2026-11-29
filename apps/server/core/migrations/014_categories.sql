-- D53 : OAV, films et spéciaux. Les saisons avaient déjà une catégorie (`kind`) ; on garde les
-- relations AniList d'une œuvre pour rattacher un OAV / film seul à sa série.
ALTER TABLE anilist_media ADD COLUMN relations TEXT;          -- [{"type": "PARENT", "id": 355, "format": "TV"}, …]
