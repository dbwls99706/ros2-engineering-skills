// Test double for the part of SOEM that references/hardware-interface.md uses.
// Names, types and signatures are those of SOEM v2.0.0 (include/soem/ec_type.h, ec_main.h,
// ec_config.h and the CMake defaults of ec_options.h); unused members are left out.
// There are declarations only: the test defines the functions, and no NIC is opened.
#ifndef HWI_COMM_STUB_SOEM_H
#define HWI_COMM_STUB_SOEM_H

#include <stdint.h>

#define EC_MAXSLAVE 200
#define EC_MAXGROUP 2
#define EC_TIMEOUTRET 2000
#define EC_TIMEOUTSTATE 2000000
#define EC_NOFRAME -1

typedef uint8_t boolean;
typedef uint8_t uint8;
typedef uint16_t uint16;
typedef uint32_t uint32;

typedef enum
{
  EC_STATE_NONE = 0x00,
  EC_STATE_INIT = 0x01,
  EC_STATE_PRE_OP = 0x02,
  EC_STATE_BOOT = 0x03,
  EC_STATE_SAFE_OP = 0x04,
  EC_STATE_OPERATIONAL = 0x08,
  EC_STATE_ACK = 0x10,
  EC_STATE_ERROR = 0x10
} ec_state;

typedef struct ec_slave
{
  uint16 state;
  uint32 eep_man;
  uint32 eep_id;
  uint32 eep_rev;
  uint16 Obits;
  uint32 Obytes;  // 0 if Obits < 8
  uint8 * outputs;
  uint8 Ostartbit;
  uint16 Ibits;
  uint32 Ibytes;  // 0 if Ibits < 8
  uint8 * inputs;
  uint8 Istartbit;
} ec_slavet;

typedef struct ec_group
{
  uint16 outputsWKC;
  uint16 inputsWKC;
} ec_groupt;

typedef struct ecx_context ecx_contextt;
struct ecx_context
{
  ec_slavet slavelist[EC_MAXSLAVE];
  int slavecount;
  ec_groupt grouplist[EC_MAXGROUP];
};

extern "C" {
int ecx_init(ecx_contextt * context, const char * ifname);
void ecx_close(ecx_contextt * context);
int ecx_config_init(ecx_contextt * context);
int ecx_config_map_group(ecx_contextt * context, void * pIOmap, uint8 group);
int ecx_writestate(ecx_contextt * context, uint16 slave);
uint16 ecx_statecheck(ecx_contextt * context, uint16 slave, uint16 reqstate, int timeout);
int ecx_send_processdata(ecx_contextt * context);
int ecx_receive_processdata(ecx_contextt * context, int timeout);
}

#endif  // HWI_COMM_STUB_SOEM_H
