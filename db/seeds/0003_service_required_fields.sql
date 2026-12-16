-- 0003: the input each seeded service needs, so the catalogue can ask for it.
--
-- US-08: "each shows its services and required fields (for example meter number
-- or phone number) and min and max amounts". Min and max were seeded; the input
-- was not, so all four services answered required_fields: [] and a client had no
-- way to know it has to ask for a meter number before it can pay an electricity
-- bill.
--
-- The shape is the one biller_services documents in 0001:
--   [{"name": "meter", "label": "Meter number"}]
--
-- Only rows whose list is still empty are written: a service an admin has given
-- input fields of its own keeps them, the same rule the rest of the seed follows.
UPDATE biller_services s
   SET required_fields = v.fields::jsonb
  FROM billers b,
       (VALUES
         ('ELECTROCO', 'Electricity',   '[{"name": "meter", "label": "Meter number"}]'),
         ('AQUACO',    'Water',         '[{"name": "meter", "label": "Meter number"}]'),
         ('TOPUPNET',  'Mobile top-up', '[{"name": "phone", "label": "Phone number"}]'),
         ('NETCO',     'Internet',      '[{"name": "subscriber", "label": "Subscriber number"}]')
       ) AS v(code, service, fields)
 WHERE s.biller_id = b.id
   AND b.code = v.code
   AND s.name = v.service
   AND s.required_fields = '[]'::jsonb;
