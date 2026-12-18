targetScope = 'resourceGroup'

@description('Proposal only. Deployment requires separate approval of its exact what-if.')
param location string = 'eastus2'
param virtualNetworkName string = 'vnet-accel-dev-eus2'
param runnerSubnetName string = 'snet-cicd-runners'
param registryName string = 'acracceldeveus2nxlsqv'

@description('Fresh writable properties of the existing subnet; preserve its NSG and address.')
param runnerSubnetProperties object

@description('Administrator public key only. Preview may use an ephemeral key; deployment needs an approved retained key.')
param adminSshPublicKey string

var suffix = 'finagent-build-dev-eus2'
var tags = {
  purpose: 'finagent-private-build'
  temporary: 'true'
}

resource vnet 'Microsoft.Network/virtualNetworks@2024-05-01' existing = {
  name: virtualNetworkName
}

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: registryName
}

resource egressAddress 'Microsoft.Network/publicIPAddresses@2024-05-01' = {
  name: 'pip-${suffix}'
  location: location
  tags: tags
  sku: {
    name: 'Standard'
  }
  properties: {
    publicIPAllocationMethod: 'Static'
    publicIPAddressVersion: 'IPv4'
  }
}

resource egress 'Microsoft.Network/natGateways@2024-05-01' = {
  name: 'nat-${suffix}'
  location: location
  tags: tags
  sku: {
    name: 'Standard'
  }
  properties: {
    idleTimeoutInMinutes: 4
    publicIpAddresses: [
      { id: egressAddress.id }
    ]
  }
}

resource runners 'Microsoft.Network/virtualNetworks/subnets@2024-05-01' = {
  parent: vnet
  name: runnerSubnetName
  properties: union(runnerSubnetProperties, {
    natGateway: { id: egress.id }
    defaultOutboundAccess: false
  })
}

resource nic 'Microsoft.Network/networkInterfaces@2024-05-01' = {
  name: 'nic-${suffix}'
  location: location
  tags: tags
  properties: {
    ipConfigurations: [
      {
        name: 'private'
        properties: {
          privateIPAllocationMethod: 'Dynamic'
          subnet: { id: runners.id }
        }
      }
    ]
  }
}

resource builder 'Microsoft.Compute/virtualMachines@2024-07-01' = {
  name: 'vm-${suffix}'
  location: location
  zones: ['2']
  tags: tags
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    hardwareProfile: {
      vmSize: 'Standard_D2as_v6'
    }
    storageProfile: {
      imageReference: {
        publisher: 'Canonical'
        offer: 'ubuntu-24_04-lts'
        sku: 'server'
        version: '24.04.202612110'
      }
      osDisk: {
        name: 'disk-${suffix}-os'
        createOption: 'FromImage'
        diskSizeGB: 32
        managedDisk: {
          storageAccountType: 'StandardSSD_LRS'
        }
        deleteOption: 'Delete'
      }
    }
    osProfile: {
      computerName: 'finagent-builder'
      adminUsername: 'finagentbuilder'
      linuxConfiguration: {
        disablePasswordAuthentication: true
        provisionVMAgent: true
        ssh: {
          publicKeys: [
            {
              path: '/home/finagentbuilder/.ssh/authorized_keys'
              keyData: adminSshPublicKey
            }
          ]
        }
      }
    }
    securityProfile: {
      securityType: 'TrustedLaunch'
      uefiSettings: {
        secureBootEnabled: true
        vTpmEnabled: true
      }
    }
    networkProfile: {
      networkInterfaces: [
        {
          id: nic.id
          properties: { deleteOption: 'Delete' }
        }
      ]
    }
    diagnosticsProfile: {
      bootDiagnostics: {
        enabled: true
      }
    }
  }
}

resource registryPush 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: registry
  name: guid(registry.id, builder.id, 'AcrPush')
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '8311e382-0749-4cb8-b61a-304f252e45ec')
    principalId: builder.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

output builderResourceId string = builder.id
output registryResourceId string = registry.id
output subnetResourceId string = runners.id
