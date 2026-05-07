import asyncio
import os
import asyncpg

async def seed():
    url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg", "postgresql")
    conn = await asyncpg.connect(url)
    
    await conn.execute("""
        INSERT INTO clients (id, name, slug, to_number, timezone, is_active, owner_phone,
            business_type, feature_reminders, feature_waitlist, feature_owner_approval,
            cal_key_ref, created_at, updated_at)
        VALUES (
            'a0000000-0000-0000-0000-000000000001',
            'Demo Cliente', 'demo-cliente', '+39000000000', 'Europe/Rome', true,
            '+39000000000', 'generico', true, true, true, 'CLIENT0',
            NOW(), NOW()
        ) ON CONFLICT (id) DO NOTHING
    """)
    print("client ok")
    
    await conn.execute("""
        INSERT INTO services (id, tenant_id, name, slug, cal_event_type_id, duration_min, is_active, created_at, updated_at)
        VALUES (
            'b0000000-0000-0000-0000-000000000001',
            'a0000000-0000-0000-0000-000000000001',
            'Visita Demo', 'visita-demo', 4753202, 35, true,
            NOW(), NOW()
        ) ON CONFLICT (id) DO NOTHING
    """)
    print("service ok")
    
    await conn.close()
    print("seed completato")

asyncio.run(seed())
