-- extarcat_candidate_info.sql
-- Extracts all verified-source candidate data for ONE candidate as a single JSONB document,
-- ready to be passed to an AI model for CV generation.
--
-- Usage:
--   1. Replace the UUID in the `params` CTE below with the target candidate id
--      (candidate_profiles.id). Example for psql instead:
--          psql -d job_search -v candidate_id=<uuid> -f extarcat_candidate_info.sql
--      and replace the literal with  :'candidate_id'::uuid
--   2. Run the query. It returns exactly one row with one column `candidate_data` (jsonb),
--      or zero rows if the candidate does not exist.
--
-- Output structure:
--   profile, skills[], work_experiences[] (with achievements[] and skills[]),
--   projects[] (with skills[]), education[], languages[]
-- Ordering: experiences by sort_order, then newest first; projects/education newest first.

WITH params AS (
    SELECT '00000000-0000-0000-0000-000000000000'::uuid AS candidate_id   -- <-- candidate id
)
SELECT jsonb_strip_nulls(jsonb_build_object(
    'profile', jsonb_build_object(
        'id',                      cp.id,
        'full_name',               cp.full_name,
        'headline',                cp.headline,
        'professional_summary',    cp.professional_summary,
        'email',                   cp.email,
        'phone',                   cp.phone,
        'location',                cp.location,
        'country_code',            cp.country_code,
        'linkedin_url',            cp.linkedin_url,
        'github_url',              cp.github_url,
        'portfolio_url',           cp.portfolio_url,
        'remote_preference',       cp.remote_preference,
        'employment_preferences',  cp.employment_preferences
    ),

    'skills', COALESCE((
        SELECT jsonb_agg(jsonb_build_object(
                   'name',             s.name,
                   'category',         s.category,
                   'proficiency',      csk.proficiency,
                   'years_experience', csk.years_experience,
                   'last_used',        csk.last_used,
                   'notes',            csk.notes
               ) ORDER BY s.category NULLS LAST, csk.years_experience DESC NULLS LAST, s.name)
        FROM public.candidate_skills csk
        JOIN public.skills s ON s.id = csk.skill_id
        WHERE csk.candidate_id = cp.id
    ), '[]'::jsonb),

    'work_experiences', COALESCE((
        SELECT jsonb_agg(jsonb_build_object(
                   'company_name',    we.company_name,
                   'company_industry', c.industry,
                   'company_website', c.website,
                   'position',        we.position,
                   'employment_type', we.employment_type,
                   'location',        we.location,
                   'start_date',      we.start_date,
                   'end_date',        we.end_date,
                   'is_current',      we.is_current,
                   'description',     we.description,
                   'skills', COALESCE((
                       SELECT jsonb_agg(s.name ORDER BY s.name)
                       FROM public.experience_skills es
                       JOIN public.skills s ON s.id = es.skill_id
                       WHERE es.experience_id = we.id
                   ), '[]'::jsonb),
                   'achievements', COALESCE((
                       SELECT jsonb_agg(jsonb_build_object(
                                  'title',             a.title,
                                  'description',       a.description,
                                  'measurable_result', a.measurable_result,
                                  'is_verified',       a.is_verified
                              ) ORDER BY a.created_at)
                       FROM public.achievements a
                       WHERE a.experience_id = we.id
                   ), '[]'::jsonb)
               ) ORDER BY we.sort_order, we.start_date DESC)
        FROM public.work_experiences we
        LEFT JOIN public.companies c ON c.id = we.company_id
        WHERE we.candidate_id = cp.id
    ), '[]'::jsonb),

    'projects', COALESCE((
        SELECT jsonb_agg(jsonb_build_object(
                   'name',        p.name,
                   'role',        p.role,
                   'description', p.description,
                   'project_url', p.project_url,
                   'start_date',  p.start_date,
                   'end_date',    p.end_date,
                   'skills', COALESCE((
                       SELECT jsonb_agg(s.name ORDER BY s.name)
                       FROM public.project_skills ps
                       JOIN public.skills s ON s.id = ps.skill_id
                       WHERE ps.project_id = p.id
                   ), '[]'::jsonb)
               ) ORDER BY p.end_date DESC NULLS FIRST, p.start_date DESC NULLS LAST)
        FROM public.candidate_projects p
        WHERE p.candidate_id = cp.id
    ), '[]'::jsonb),

    'education', COALESCE((
        SELECT jsonb_agg(jsonb_build_object(
                   'institution',    e.institution,
                   'degree',         e.degree,
                   'field_of_study', e.field_of_study,
                   'start_date',     e.start_date,
                   'end_date',       e.end_date,
                   'description',    e.description
               ) ORDER BY e.end_date DESC NULLS FIRST, e.start_date DESC NULLS LAST)
        FROM public.candidate_education e
        WHERE e.candidate_id = cp.id
    ), '[]'::jsonb),

    'languages', COALESCE((
        SELECT jsonb_agg(jsonb_build_object(
                   'language',    l.language,
                   'proficiency', l.proficiency
               ) ORDER BY l.language)
        FROM public.candidate_languages l
        WHERE l.candidate_id = cp.id
    ), '[]'::jsonb)
)) AS candidate_data
FROM public.candidate_profiles cp
JOIN params ON params.candidate_id = cp.id;
