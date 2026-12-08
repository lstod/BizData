-- Who may see which engagement, and which token subject is which person.
--
-- Applied by scripts/seed.py after the six generated tables are loaded and before their
-- rows are scoped by db/rls.sql. Dropped by db/schema.sql, ahead of the six, on every
-- full seed.
--
-- engagement_access is the synthetic stand-in for an HR sync: the generator writes one
-- row per (person, engagement) it staffed, 'lead' for the engagement's lead and 'staff'
-- for everyone else on it. Service principals (the eval harness, the check scripts) are
-- not people and have no people row; they carry negative ids and a 'service' row on every
-- engagement, and the check constraint keeps the two kinds from being confused.
--
-- principal_map is not scoped. It has to be readable before anyone is known, because
-- resolving the caller is what reading it is for.
--
-- `if not exists` is for `seed.py --no-schema`, which loads on top of whatever schema is
-- there: a database seeded before these tables existed gets them, and one that has them
-- is left alone, which is what --no-schema does with the other six.

create table if not exists principal_map (
    sub        text    primary key,  -- token subject, or a service principal's name
    person_id  integer not null,
    kind       text    not null check (kind in ('person', 'service'))
);

create table if not exists engagement_access (
    person_id      integer not null,
    engagement_id  integer not null references engagements (id),
    role           text    not null check (role in ('lead', 'staff', 'service')),
    primary key (person_id, engagement_id),
    check ((role = 'service') = (person_id < 0))
);
