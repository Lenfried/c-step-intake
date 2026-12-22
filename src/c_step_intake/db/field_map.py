# -*- coding: utf-8 -*-
"""Declarative mapping from Plone fields to PostgreSQL columns.

This module is the single source of truth for the mapping. Our team owns it
and the insert that uses it (``db.writer``). It deliberately imports nothing
from Plone so it can be read, diffed and unit-tested as plain data -- values
for derived columns are supplied by ``serializer.DERIVED``.

Each program writes to its **own** table (see :data:`TABLES`), so there is no
``program`` discriminator column: the program is implied by which table the
row goes to, which is why the insert needs ``table_for(program)`` alongside
the row itself.

A row is written only when an application is **accepted**. Undecided and
rejected applications stay in Plone and never reach the table. Once a row
exists the database owns it: ``program_status`` (enrolment status) is set by
the insert or a column default and changed only on the database side, so the
hand-off must insert and never update.

The STEP mappings below are reconciled against the live STEP students table.
The CSTEP ones are provisional -- that table does not exist yet.

``tests/test_field_map.py`` fails if a schema field is added without either a
mapping here or an explicit entry in :data:`UNMAPPED`, so the map cannot
silently fall behind the form.
"""
from dataclasses import dataclass
from typing import Optional
from typing import Tuple


STEP = 'step'
CSTEP = 'cstep'
BOTH = (STEP, CSTEP)

#: Table per program.
#: The STEP name is confirmed; the CSTEP one is tentative.
TABLES = {
    STEP: 'step_student',
    CSTEP: 'cstep_student',  # tentative: the CSTEP table does not exist yet
}


@dataclass(frozen=True)
class Mapping:
    """One Plone field (or derived value) mapped to one PostgreSQL column."""

    column: str
    pg_type: str
    programs: Tuple[str, ...]
    #: Plone field name, or None when the value is derived (see DERIVED).
    field: Optional[str] = None
    #: Plone field names a *derived* column's DERIVED function reads, when
    #: that isn't just ``field`` (e.g. major_at_application reads major).
    #: Declared here so mapped_fields() can still see these fields as
    #: accounted for, even though no single column maps to them directly.
    source_fields: Tuple[str, ...] = ()
    #: True when the column holds personally identifiable information.
    pii: bool = False
    note: str = ''


#: Target columns, reconciled against the live step_student table. Audit
#: detail (decision reason, time, rules version) is not written to the
#: database; it stays in Plone annotations.
APPLICATIONS = (
    # --- keys and provenance -------------------------------------------
    Mapping('student_id', 'uuid', BOTH,
            note='Plone UID, written in the dashed form the table already '
                 'uses (04e42317-bea7-44c6-964b-aa6944518988). Opaque by '
                 'design; stable for the life of the application.'),
    Mapping('application_date', 'date', BOTH,
            note='Object creation date. See field_mapping.md Q8: arguably '
                 'should be the first-submit date instead.'),
    Mapping('created_date', 'date', BOTH,
            note='Object creation date; same value as application_date today.'),
    Mapping('last_update', 'date', BOTH, note='Object modification date.'),

    # --- identity -------------------------------------------------------
    Mapping('first_name', 'text', BOTH, field='first_name', pii=True),
    Mapping('last_name', 'text', BOTH, field='last_name', pii=True),
    Mapping('date_of_birth', 'date', BOTH, field='date_of_birth', pii=True),
    Mapping('gender', 'text', BOTH, field='gender'),
    Mapping('ethnicity', 'text', BOTH, field='ethnicity'),

    # --- contact --------------------------------------------------------
    Mapping('student_email', 'text', BOTH, field='student_email', pii=True),
    Mapping('student_phone_number', 'text', BOTH,
            field='student_phone_number', pii=True,
            note='Present on the live table. Required of every applicant.'),
    Mapping('street_address', 'text', BOTH, field='street_address', pii=True),
    Mapping('city', 'text', BOTH, field='city'),
    Mapping('state', 'text', BOTH, field='state'),
    Mapping('zip_code', 'text', BOTH, field='zip_code',
            note='LIVE COLUMN IS integer -- IT must change it to text before '
                 'go-live. ZIP+4 and leading zeros (NY 06390) are '
                 'unstorable as an integer.'),
    Mapping('nys_resident', 'boolean', BOTH, field='nys_resident'),

    # --- household ------------------------------------------------------
    Mapping('household_size', 'integer', BOTH, field='household_size'),
    Mapping('household_income', 'integer', BOTH, field='household_income',
            pii=True,
            note='Nullable: applicant may use a categorical indicator '
                 'instead. Live column is integer, so cents are dropped at '
                 'write -- acceptable for annual household income.'),
    Mapping('other_economic_disadvantage', 'text', BOTH,
            field='other_economic_disadvantage',
            note='Stores public_assistance, foster_care or ward_of_state.'),

    # --- STEP only ------------------------------------------------------
    Mapping('free_reduced_lunch', 'boolean', (STEP,),
            field='free_reduced_lunch'),
    Mapping('school_name', 'text', (STEP,),
            source_fields=('school_name',),
            note='The listed school in NYSED reporting format ("NAME  '
                 '(COUNTY) BEDSCODE"), or school_name_other as typed when '
                 'the school is not listed.'),
    Mapping('current_grade', 'integer', (STEP,), field='current_grade',
            note='Live column is integer; the form only offers 7-12, and '
                 'the serializer writes it as an int. See field_mapping.md '
                 'Q9.'),
    Mapping('cumulative_gpa', 'numeric', (STEP,), field='cumulative_gpa',
            note='0-100 or 4.0 scale; ambiguous until gpa_scale is asked.'),
    Mapping('parent1_first_name', 'text', (STEP,), field='parent1_first_name',
            pii=True),
    Mapping('parent1_last_name', 'text', (STEP,), field='parent1_last_name',
            pii=True),
    Mapping('parent1_email', 'text', (STEP,), field='parent1_email', pii=True),
    Mapping('parent1_phone', 'text', (STEP,), field='parent1_phone', pii=True),
    Mapping('parent2_first_name', 'text', (STEP,), field='parent2_first_name',
            pii=True),
    Mapping('parent2_last_name', 'text', (STEP,), field='parent2_last_name',
            pii=True),
    Mapping('parent2_email', 'text', (STEP,), field='parent2_email', pii=True),
    Mapping('parent2_phone', 'text', (STEP,), field='parent2_phone', pii=True),

    # --- CSTEP only -----------------------------------------------------
    # Provisional. The CSTEP tables do not exist yet -- development on the
    # CSTEP side is not authorised, so none of these have been reconciled
    # against a live column. Expect them to mirror a cstep students table the
    # same way the STEP block above mirrors its own.
    Mapping('empl_id', 'text', (CSTEP,), field='emplid', pii=True),
    Mapping('classification', 'text', (CSTEP,), field='classification'),
    Mapping('major_at_application', 'text', (CSTEP,),
            source_fields=('major',),
            note='major, or major_other when major is other.'),
    Mapping('degree_type', 'text', (CSTEP,), field='degree_type'),
    Mapping('gpa', 'numeric', (CSTEP,), field='gpa',
            note='4.0 scale; the CSTEP form constrains it, so no scale '
                 'column is needed.'),
    Mapping('statement_support', 'text', (CSTEP,), field='support_statement'),
    Mapping('career_aspiration', 'text', (CSTEP,), field='career_aspiration',
            note='Alternate eligibility basis for an applicant whose major is '
                 'not itself STEM/licensure; see docs/eligibility_rules.md.'),
    Mapping('consent', 'boolean', (CSTEP,), field='consent'),
    Mapping('email_consent', 'boolean', (CSTEP,), field='email_consent',
            note='Governs whether the program may email them.'),

    # --- decision -------------------------------------------------------
    Mapping('accepted_date', 'date', BOTH,
            note='Date of the accept transition. Always set, because a row '
                 'is only written on acceptance.'),
)

#: Fields deliberately not written to PostgreSQL. Listing one here is a
#: decision, not an omission -- test_field_map.py requires every schema field
#: to appear either in APPLICATIONS or here.
UNMAPPED = {
    'major_other': 'Merged into major_at_application.',
    'school_name_other': 'Merged into school_name.',
    'stem_statement': 'STEP condition 3b (STEM need). Read by program staff '
                      'during review in Plone; not stored in step_student.',
}

#: Columns on the live table that this add-on never populates. They belong to
#: enrolment, which happens after acceptance and outside this add-on.
NOT_POPULATED = {
    'program_status': 'Enrolment status. Set by the insert (or a column '
                      'default) when the row is created on acceptance, then '
                      'owned by the database side. Plone never writes it and '
                      'never updates an existing row.',
    'exit_date': 'Set when a student leaves the program; no application '
                 'analogue.',
}


def table_for(program):
    """Return the table ``program`` writes to."""
    return TABLES[program]


def columns_for(program):
    """Return the mappings that apply to ``program``, in column order."""
    return tuple(m for m in APPLICATIONS if program in m.programs)


def mapped_fields():
    """Return every Plone field name accounted for by some column.

    Includes both fields mapped directly (``field``) and fields a derived
    column's getter reads instead (``source_fields``) -- e.g.
    major_at_application has no ``field`` of its own but is derived from major.
    """
    direct = {m.field for m in APPLICATIONS if m.field}
    indirect = {name for m in APPLICATIONS for name in m.source_fields}
    return direct | indirect


def pii_columns():
    """Return the columns holding PII, for IT's access-control review."""
    return tuple(m.column for m in APPLICATIONS if m.pii)
