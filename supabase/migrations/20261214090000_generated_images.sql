-- Gallery for the image studio. The picture itself lives in the existing
-- `attachments` storage bucket under <user_id>/generated/<id>.<ext> (the same
-- per-user folder scheme chat uploads use); this table holds what is needed to
-- show it again and to reproduce it: prompt, seed and engine version.
create table public.generated_images (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null default auth.uid() references auth.users(id) on delete cascade,
    kind text not null check (kind in ('generate', 'edit')),
    storage_path text not null,
    prompt text,
    seed bigint,
    engine text,
    model_version text,
    reproducible boolean not null default false,
    width int not null,
    height int not null,
    meta jsonb not null default '{}'::jsonb,   -- how the prompt was read / which edits were applied
    created_at timestamptz not null default now()
);

create index generated_images_user_recency_idx
    on public.generated_images (user_id, created_at desc);

alter table public.generated_images enable row level security;

create policy "own generated images: select" on public.generated_images
    for select using (user_id = (select auth.uid()));
create policy "own generated images: insert" on public.generated_images
    for insert with check (user_id = (select auth.uid()));
create policy "own generated images: delete" on public.generated_images
    for delete using (user_id = (select auth.uid()));
-- No update policy: a saved image is immutable; an edit is saved as a new row.
