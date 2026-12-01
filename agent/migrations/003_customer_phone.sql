-- IJOMS assistant Phase 2/3: look up a customer by phone within one business (admin optout /
-- delete-customer, CustomerRepo.find_by_phone). Idempotent.
create index if not exists customers_phone_idx on customers (business_id, phone_e164)
  where phone_e164 is not null;
